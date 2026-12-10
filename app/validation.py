"""Strict request validation (HTTP 400 contract) and event sanitization."""
from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Any

from .constants import (
    AGE_BANDS, DATE_RE, DECISIONS, ENVELOPE, EVENT_TYPE_SET, MONEY_TYPES,
    REASONS, TS_RE, TYPE_SCHEMA,
)

_TS = re.compile(TS_RE)
_DATE = re.compile(DATE_RE)


class Rejected(Exception):
    def __init__(self, status: int, code: str):
        self.status = status
        self.code = code


def is_strict_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def valid_ts(v: Any) -> bool:
    if not isinstance(v, str) or not _TS.match(v):
        return False
    try:
        datetime.fromisoformat(v)
    except ValueError:
        return False
    return True


def valid_date(v: Any) -> bool:
    if not isinstance(v, str) or not _DATE.match(v):
        return False
    try:
        date.fromisoformat(v)
    except ValueError:
        return False
    return True


def _reject_const(x):
    raise ValueError("bad constant " + x)


def canonical(event: dict) -> str:
    """Canonical JSON payload string for strict idempotency / 409 PAYLOAD_MISMATCH."""
    return json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# value checks
# ---------------------------------------------------------------------------
def _ok_value(v: Any, kind: Any) -> bool:
    if isinstance(kind, dict):
        return isinstance(v, dict) and _invalid_pass(v, kind)
    if isinstance(kind, frozenset):
        return isinstance(v, str) and v in kind
    if kind == "str":
        return isinstance(v, str)
    if kind == "int_pos":
        return is_strict_int(v) and v > 0
    if kind == "int_nn":
        return is_strict_int(v) and v >= 0
    if kind == "int_ge1":
        return is_strict_int(v) and v >= 1
    if kind == "bool":
        return isinstance(v, bool)
    if kind == "ts":
        return valid_ts(v)
    if kind == "date_null":
        return v is None or valid_date(v)
    return True


def _split(name: str):
    return (name[:-1], True) if name.endswith("?") else (name, False)


def _missing_pass(obj: dict, spec: dict) -> bool:
    """True if some required field is missing."""
    for raw, kind in spec.items():
        name, optional = _split(raw)
        if kind == "date_null":
            if name not in obj:
                return True
            continue
        if kind == "custom":
            continue
        v = obj.get(name)
        if v is None:
            if optional:
                continue
            return True
        if isinstance(kind, dict) and isinstance(v, dict):
            if _missing_pass(v, kind):
                return True
    return False


def _invalid_pass(obj: dict, spec: dict) -> bool:
    """True if every present field is valid."""
    for raw, kind in spec.items():
        name, optional = _split(raw)
        if kind == "custom":
            continue
        v = obj.get(name)
        if v is None and optional:
            continue
        if not _ok_value(v, kind):
            return False
    return True


# ---------------------------------------------------------------------------
# rules / config
# ---------------------------------------------------------------------------
def _ruleset_missing(rs: Any) -> bool:
    if not isinstance(rs, dict):
        return False
    for k in ("version", "default", "rules"):
        if rs.get(k) is None:
            return True
    d = rs["default"]
    if isinstance(d, dict):
        for k in ("decision", "reason"):
            if d.get(k) is None:
                return True
    if isinstance(rs["rules"], list):
        for r in rs["rules"]:
            if isinstance(r, dict):
                for k in ("id", "priority", "enabled", "text"):
                    if r.get(k) is None:
                        return True
    return False


def _ruleset_valid(rs: Any) -> bool:
    if not isinstance(rs, dict):
        return False
    if not isinstance(rs["version"], str):
        return False
    d = rs["default"]
    if not isinstance(d, dict):
        return False
    if not (isinstance(d["decision"], str) and d["decision"] in DECISIONS):
        return False
    if not (isinstance(d["reason"], str) and d["reason"] in REASONS):
        return False
    if not isinstance(rs["rules"], list):
        return False
    for r in rs["rules"]:
        if not isinstance(r, dict):
            return False
        if not (isinstance(r["id"], str) and isinstance(r["text"], str)
                and is_strict_int(r["priority"]) and isinstance(r["enabled"], bool)):
            return False
    return True


def _config_missing(cfg: Any) -> bool:
    if not isinstance(cfg, dict):
        return False
    for k in ("night_start", "night_end", "hold_capacity_per_hour",
              "gap_timeout_ms", "accounts", "rules"):
        if cfg.get(k) is None:
            return True
    if isinstance(cfg["accounts"], list):
        for a in cfg["accounts"]:
            if isinstance(a, dict):
                for k in ("account_id", "customer_id", "balance"):
                    if a.get(k) is None:
                        return True
    return _ruleset_missing(cfg["rules"])


def _config_valid(cfg: Any) -> bool:
    if not isinstance(cfg, dict):
        return False
    if not (valid_ts(cfg["night_start"]) and valid_ts(cfg["night_end"])):
        return False
    h, g = cfg["hold_capacity_per_hour"], cfg["gap_timeout_ms"]
    if not (is_strict_int(h) and h >= 0 and is_strict_int(g) and g > 0):
        return False
    if not isinstance(cfg["accounts"], list):
        return False
    for a in cfg["accounts"]:
        if not isinstance(a, dict):
            return False
        if not (isinstance(a["account_id"], str) and isinstance(a["customer_id"], str)
                and is_strict_int(a["balance"]) and a["balance"] >= 0):
            return False
    return _ruleset_valid(cfg["rules"])


# ---------------------------------------------------------------------------
# entry points
# ---------------------------------------------------------------------------
def parse_and_validate(raw: bytes, sessions: dict) -> tuple[dict, str]:
    """Return (event, canonical) or raise Rejected."""
    try:
        text = raw.decode("utf-8")
        event = json.loads(text, parse_constant=_reject_const)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Rejected(400, "MALFORMED_JSON")
    if not isinstance(event, dict):
        raise Rejected(400, "MALFORMED_JSON")

    for k in ENVELOPE:
        if event.get(k) is None:
            raise Rejected(400, "MISSING_FIELD")

    if not (isinstance(event["session_id"], str) and event["session_id"] != ""):
        raise Rejected(400, "INVALID_FIELD")
    if not (is_strict_int(event["seq"]) and event["seq"] >= 1):
        raise Rejected(400, "INVALID_FIELD")
    if not isinstance(event["type"], str):
        raise Rejected(400, "INVALID_FIELD")
    if not (valid_ts(event["ts"]) and valid_ts(event["received_at"])):
        raise Rejected(400, "INVALID_FIELD")

    etype = event["type"]
    if etype not in EVENT_TYPE_SET:
        raise Rejected(400, "UNKNOWN_TYPE")

    sid = event["session_id"]
    if etype == "SESSION_START":
        if event["seq"] != 1:
            raise Rejected(400, "INVALID_FIELD")
    elif sid not in sessions:
        raise Rejected(400, "UNKNOWN_SESSION")

    spec = TYPE_SCHEMA[etype]
    if _missing_pass(event, spec):
        raise Rejected(400, "MISSING_FIELD")
    if etype == "SESSION_START":
        if event.get("config") is None or _config_missing(event["config"]):
            raise Rejected(400, "MISSING_FIELD")
    if etype == "RULES_UPDATE":
        if event.get("rules") is None or _ruleset_missing(event["rules"]):
            raise Rejected(400, "MISSING_FIELD")

    if not _invalid_pass(event, spec):
        raise Rejected(400, "INVALID_FIELD")
    if etype == "SESSION_START" and not _config_valid(event["config"]):
        raise Rejected(400, "INVALID_FIELD")
    if etype == "RULES_UPDATE" and not _ruleset_valid(event["rules"]):
        raise Rejected(400, "INVALID_FIELD")

    if etype in MONEY_TYPES:
        sess = sessions[sid]
        if event["account_id"] not in sess.accounts:
            raise Rejected(400, "UNKNOWN_ACCOUNT")
        if etype == "TRANSFER" and event["rail"] == "INTERNAL":
            if event["counterparty"]["account_id"] not in sess.accounts:
                raise Rejected(400, "UNKNOWN_ACCOUNT")

    return event, canonical(event)


def _sanitize_block(obj: dict, spec: dict) -> dict:
    out = {}
    for raw, kind in spec.items():
        name, _ = _split(raw)
        if name not in obj:
            continue
        v = obj[name]
        if isinstance(kind, dict) and isinstance(v, dict):
            out[name] = _sanitize_block(v, kind)
        else:
            out[name] = v
    return out


def sanitize(event: dict) -> dict:
    """Keep only envelope + fields listed for the event's type."""
    out = {k: event[k] for k in ENVELOPE}
    spec = TYPE_SCHEMA[event["type"]]
    out.update(_sanitize_block(event, {k: v for k, v in spec.items() if v != "custom"}))
    return out
