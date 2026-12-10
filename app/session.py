"""Per-night session state, idempotency, ordering buffer and sequencer."""
from __future__ import annotations

import asyncio
import copy
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from . import engine
from .validation import Rejected, parse_and_validate

log = logging.getLogger("watchtower.session")

SESSIONS: dict[str, "SessionState"] = {}


@dataclass
class Pending:
    canon: str
    event: dict
    arrived_at: float
    future: asyncio.Future


class EmptyRuleset:
    def __init__(self, decision: str, reason: str):
        self.default_decision = decision
        self.default_reason = reason
        self.rules: list = []


@dataclass
class SessionState:
    sid: str
    accounts: dict[str, int]
    gap_s: float
    hold_cap: int
    ruleset: Any
    next_seq: int = 1
    last_compile_end: float = 0.0
    stored: dict[int, tuple[str, int, dict]] = field(default_factory=dict)
    pending: dict[int, Pending] = field(default_factory=dict)
    in_flight: dict[int, Pending] = field(default_factory=dict)
    history: list = field(default_factory=list)       # [(datetime, sanitized event)]
    processed: dict[int, dict] = field(default_factory=dict)
    decisions: dict[int, str] = field(default_factory=dict)
    holds: dict[int, dict] = field(default_factory=dict)
    holds_used: dict[str, int] = field(default_factory=dict)
    frozen: set = field(default_factory=set)
    fraud_payees: set = field(default_factory=set)
    signal: asyncio.Event = field(default_factory=asyncio.Event)
    task: Any = None

    async def run(self) -> None:
        while True:
            self.signal.clear()
            while self.next_seq in self.pending:
                seq = self.next_seq
                p = self.pending.pop(seq)
                self.in_flight[seq] = p
                is_compile = p.event.get("type") in ("SESSION_START", "RULES_UPDATE")
                try:
                    status, body = await engine.process(self, p.event)
                except Exception:
                    log.exception("event processing failed sid=%s seq=%s", self.sid, seq)
                    status, body = 500, {"error": "INTERNAL"}
                if is_compile:
                    self.last_compile_end = time.monotonic()
                self.stored[seq] = (p.canon, status, body)
                self.next_seq = seq + 1
                self.in_flight.pop(seq, None)
                if not p.future.done():
                    p.future.set_result((status, copy.deepcopy(body)))
            if not self.pending:
                await self.signal.wait()
                continue
            earliest = min(x.arrived_at for x in self.pending.values())
            deadline = max(self.last_compile_end, earliest) + self.gap_s
            wait = deadline - time.monotonic()
            if wait > 0:
                try:
                    await asyncio.wait_for(self.signal.wait(), wait)
                    continue
                except asyncio.TimeoutError:
                    pass
            if self.pending and self.next_seq not in self.pending:
                self.next_seq = min(self.pending)


def _new_session(event: dict) -> SessionState:
    cfg = event["config"]
    accounts = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
    d = cfg["rules"]["default"]
    return SessionState(
        sid=event["session_id"],
        accounts=accounts,
        gap_s=cfg["gap_timeout_ms"] / 1000.0,
        hold_cap=cfg["hold_capacity_per_hour"],
        ruleset=EmptyRuleset(d["decision"], d["reason"]),
    )


async def handle(raw: bytes) -> tuple[int, dict]:
    try:
        event, canon = parse_and_validate(raw, SESSIONS)
    except Rejected as r:
        return r.status, {"error": r.code}

    sid, seq = event["session_id"], event["seq"]
    loop = asyncio.get_running_loop()
    # ---- no awaits until the future is awaited: check-then-insert is atomic ----
    sess = SESSIONS.get(sid)
    if sess is None:
        sess = _new_session(event)
        SESSIONS[sid] = sess
        fut = loop.create_future()
        sess.pending[1] = Pending(canon, event, time.monotonic(), fut)
        sess.task = asyncio.create_task(sess.run())
        sess.signal.set()
        status, body = await asyncio.shield(fut)
        return status, body

    if seq in sess.stored:
        c, status, body = sess.stored[seq]
        if c == canon:
            return status, copy.deepcopy(body)
        return 409, {"error": "PAYLOAD_MISMATCH"}

    p = sess.pending.get(seq) or sess.in_flight.get(seq)
    if p is not None:
        if p.canon != canon:
            return 409, {"error": "PAYLOAD_MISMATCH"}
        status, body = await asyncio.shield(p.future)
        return status, copy.deepcopy(body)

    if seq < sess.next_seq:
        return 409, {"error": "STALE_SEQ"}

    fut = loop.create_future()
    sess.pending[seq] = Pending(canon, event, time.monotonic(), fut)
    sess.signal.set()
    status, body = await asyncio.shield(fut)
    return status, copy.deepcopy(body)
