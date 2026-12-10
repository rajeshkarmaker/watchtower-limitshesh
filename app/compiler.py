"""Async Groq rule compiler with SHA-256 caching, single-call batching, validation, and §1.7 fallback."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

from .constants import BUILTIN_SET, DECISIONS, OPS, REASONS
from .fallback_compiler import compile_batch_deterministic

log = logging.getLogger("watchtower.compiler")

ROOT_DIR = Path(__file__).resolve().parent.parent
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"


def load_dotenv(path: Path | None = None) -> None:
    """Load key=value pairs from .env into os.environ without overriding existing vars."""
    env_path = path or (ROOT_DIR / ".env")
    if not env_path.is_file():
        return
    try:
        content = env_path.read_text(encoding="utf-8-sig")
    except OSError:
        return
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if not k:
            continue
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            v = v[1:-1]
        elif " #" in v:
            v = v.split(" #", 1)[0].rstrip()
        if k not in os.environ:
            os.environ[k] = v


# Auto-load .env on import so local `uvicorn app.main:app` works out of the box.
load_dotenv()

# Lightest active Groq model first, followed by independent model quota buckets.
DEFAULT_MODEL = "openai/gpt-oss-20b"
DEFAULT_FALLBACKS = (
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-120b",
)

TOTAL_BUDGET_S = 5.8
PER_ATTEMPT_TIMEOUT_S = 2.8
MIN_RETRY_BUDGET_S = 0.8
COOLDOWN_ERR_S = 15.0
COOLDOWN_429_S = 35.0

_HTTP_CLIENTS: dict[int, httpx.AsyncClient] = {}
_DEAD_MODELS: set[str] = set()
_NO_REASONING_EFFORT_MODELS: set[str] = set()
_COOLDOWN_UNTIL: dict[str, float] = {}

# Global cache & in-flight deduplication across concurrent sessions.
CACHE: dict[str, dict] = {}
INFLIGHT: dict[str, asyncio.Future] = {}


class CompilationError(Exception):
    pass


@dataclass
class CompiledRuleset:
    default_decision: str
    default_reason: str
    rules: list[dict]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def seed_cache(text: str, compiled: dict) -> None:
    """Seed the compiler cache (used by deterministic unit tests)."""
    CACHE[_sha(text)] = copy.deepcopy(compiled)


def clear_cache() -> None:
    CACHE.clear()


def get_models() -> list[str]:
    primary = os.environ.get("GROQ_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    raw_fb = os.environ.get("GROQ_FALLBACK_MODELS", "")
    if raw_fb.strip():
        fallbacks = [m.strip() for m in raw_fb.split(",") if m.strip()]
    else:
        fallbacks = []
    ordered: list[str] = []
    for m in [primary, *fallbacks, *DEFAULT_FALLBACKS]:
        if m and m not in ordered:
            ordered.append(m)
    return ordered


def _get_api_key() -> str:
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if not key:
        load_dotenv()
        key = os.environ.get("GROQ_API_KEY", "").strip()
    if not key:
        raise CompilationError("GROQ_API_KEY not set")
    return key


def _get_http_client() -> httpx.AsyncClient:
    loop_id = id(asyncio.get_running_loop())
    client = _HTTP_CLIENTS.get(loop_id)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(timeout=8.0)
        _HTTP_CLIENTS[loop_id] = client
    return client


async def warmup() -> None:
    """No-op: never make LLM API calls outside SESSION_START / RULES_UPDATE."""
    load_dotenv()


# ---------------------------------------------------------------------------
# Token-efficient System Prompt (~1,550 tokens: 100% of keywords, §1.3-1.7, traps & 6 few-shots)
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = r"""You are a deterministic compiler for the Byte City Bank Night Watch fraud rule language.
Translate each natural-English rule into an exact JSON AST. Return JSON ONLY:
{"rules":[{"id":"<exact input id>","when":<cond>,"then":{"decision":"APPROVE"|"HOLD"|"DECLINE","reason":"ACCOUNT_TAKEOVER"|"MULE_ACTIVITY"|"SOCIAL_ENGINEERING_SCAM"|"CARD_TESTING"|"DORMANT_REACTIVATION"|"NONE","freeze":true|false},"stop":true|false}]}

1. CONDITIONS & OPERATORS (§1.3-1.4)
- Forms: {"fact":kw,"op":op,"value":v} | {"all":[c,...]} (empty=true) | {"any":[c,...]} (empty=false) | {"not":c}
- eq, neq: exact same JSON type & value (case-sensitive strings, bool != int).
- gt, gte, lt, lte: integer value.
- in, not_in: array value (empty array: in=false, not_in=true).
- contains_any: array of strings (case-insensitive NFC substring).
- is_missing: value MUST be null (fact is missing or null).
- Strict types: booleans are true/false, NOT numbers! "equals the number 1" on boolean fact -> {"op":"eq","value":1}. "the string \"7000\"" -> "7000".

2. DESK CONVENTIONS (§1.7)
- Enforce the text literally even if it contradicts reason/memo; NEVER add extra conditions.
- Boundaries: "X or more"/"at least X"->gte; "X or less"/"no more than X"/"at most X"->lte; "more than X"->gt; "less than X"->lt.
- Negation/missing: "is not equal to"/"is something other than"->neq; "it is not the case that ..."->{"not":...} over whole group; "is missing or null"->is_missing (value:null).
- Lists: "is one of"->in; "is none of" (EVEN 1 item: 'is none of these: "BD"')->not_in:["BD"] (NEVER neq!); "contains any of these, ignoring case"->contains_any (keep exact Bangla/English strings).
- Empty: "one of an empty list"->in:[]; "none of an empty list"->not_in:[]; "all of an empty list of conditions"->{"all":[]}; "any of an empty list of conditions"->{"any":[]}.
- Plain-word enums:
  * Event types (event.type): LOGIN(login), DEVICE_CHANGE(device change), SIM_SWAP(SIM swap), PASSWORD_RESET(password reset), BENEFICIARY_ADD(beneficiary add), TRANSFER(transfer), MFS_CASHOUT(MFS cash-out), CARD_TXN(card payment), BILL_PAY(bill payment), SALARY_CREDIT(salary credit), REMITTANCE_IN(incoming remittance), ANALYST_VERDICT(analyst verdict).
  * CRITICAL: When a phrase simply defines a TRANSFER-only built-in fact (e.g. "it's a transfer to a payee they have never paid before"), emit ONLY {"fact":"counterparty.is_new","op":"eq","value":true} — do NOT add event.type=="TRANSFER"!
  * event.rail: "NPSB"|"BEFTN"|"RTGS"|"INTERNAL" ("sent by RTGS"->event.rail eq "RTGS").
  * event.customer.segment: "STUDENT"|"SALARIED"|"BUSINESS"|"ELDERLY"|"EXPAT_FAMILY"|"GENERAL" ("elderly customers"->"ELDERLY").
  * event.customer.age_band: "18-25"|"26-35"|"36-45"|"46-59"|"60+" ("aged 60 or more"->"60+").
  * event.entry_mode: "ONLINE"|"POS" ("paid online"->"ONLINE", "at a point of sale"->"POS").
  * event.verdict: "FRAUD"|"LEGIT".
- Outcomes:
  * decision: "approve"->APPROVE, "hold"->HOLD, "decline"->DECLINE.
  * reason: "account takeover"->ACCOUNT_TAKEOVER, "mule activity"->MULE_ACTIVITY, "social engineering scam"->SOCIAL_ENGINEERING_SCAM, "card testing"->CARD_TESTING, "dormant reactivation"->DORMANT_REACTIVATION, "no fraud reason"->NONE.
  * freeze: "freeze the account"->true (ONLY on DECLINE; else false).
  * stop: "don't check any further rules"->true; "keep checking the rest"->false.

3. KEYWORD TABLE (§2 — ONLY THESE EXIST)
A) 36 Event fields:
event.type, event.amount, event.account_id, event.customer.id, event.customer.segment, event.customer.age_band, event.customer.account_age_days (days since opened), event.customer.last_active_days (days since last active before tonight), event.customer.avg_monthly_out, event.customer.home_geo (usual city/district), event.geo (where event made), event.device_id, event.rail, event.memo, event.counterparty.account_id (payee account), event.counterparty.bank, event.counterparty.name, event.counterparty.first_seen (YYYY-MM-DD or null), event.agent_id (MFS agent), event.card_id, event.merchant.id, event.merchant.category, event.merchant.country, event.entry_mode, event.biller_category, event.source (salary payer), event.source_country (remittance origin), event.success (whether login worked), event.old_device_id, event.new_device_id, event.method (password reset method), event.beneficiary.account_id, event.beneficiary.bank, event.beneficiary.name, event.ref_seq, event.verdict.

B) 8 Built-in facts:
- account.balance : available balance of account_id just before event (money-out).
- txn.hour : Dhaka clock hour 0-23 when event happened (money-out).
- txn.geo_is_home : bool, geo == customer.home_geo (TRANSFER/MFS_CASHOUT).
- txn.amount_pct_of_monthly_avg : int, floor(amount*100/max(1,avg_monthly_out)) (money-out).
- counterparty.is_new : bool, transfer to payee never paid before (first_seen is null, TRANSFER).
- counterparty.first_seen_days : int, calendar days in Dhaka since customer first paid payee (TRANSFER).
- counterparty.confirmed_fraud : bool, analysts confirmed payee as fraudster (FRAUD verdict on earlier transfer, TRANSFER).
- counterparty.mins_since_beneficiary_add : int, whole mins since customer last added this payee as beneficiary (TRANSFER).

C) 49 Features (window [t-W, t] inclusive; inc=F means earlier events ONLY / current does NOT count; inc=T means current event ALSO counts if it qualifies; OUT4={TRANSFER,MFS_CASHOUT,CARD_TXN,BILL_PAY}):
- f.agents_90m : distinct agent_id | MFS_CASHOUT | key=account_id | 90m | inc=T
- f.bills_20m : count | BILL_PAY | key=account_id | 20m | inc=F
- f.card_cnt_5m, f.card_count_10m, f.card_txn_15m, f.card_30m : count | CARD_TXN | key=card_id | W=5,10,15,30m | inc=F (NOTE exact names per window!)
- f.card_max_120m : max amount | CARD_TXN | key=card_id | 120m | inc=T
- f.card_max_30m : max amount | CARD_TXN | key=card_id | 30m | inc=F
- f.small_card_10m : count where amount<=100 | CARD_TXN | key=card_id | 10m | inc=F
- f.cash_count_60m : count | MFS_CASHOUT | key=customer.id | 60m | inc=F
- f.cashouts_10m : count | MFS_CASHOUT | key=account_id | 10m | inc=F
- f.cash_max_45m : max amount | MFS_CASHOUT | key=account_id | 45m | inc=F
- f.cp_senders_30m : distinct account_id | TRANSFER | key=counterparty.account_id | 30m | inc=T
- f.senders_15m : distinct account_id | TRANSFER | key=counterparty.account_id | 15m | inc=T
- f.senders_to_cp_60m : distinct account_id | TRANSFER | key=counterparty.account_id | 60m | inc=T
- f.payers_60m : distinct account_id | TRANSFER | key=counterparty.account_id | 60m | inc=F
- f.cust_amt_60m : sum amount | TRANSFER,LOGIN | key=customer.id | 60m | inc=F
- f.dev_big_60m : count where amount>=10000 | TRANSFER,MFS_CASHOUT | key=device_id | 60m | inc=F
- f.dev_fail_30m : count where success==false | LOGIN | key=device_id | 30m | inc=F
- f.dev_people_60m : distinct customer.id | LOGIN,TRANSFER | key=device_id | 60m | inc=F
- f.devices_60m : distinct device_id | LOGIN | key=customer.id | 60m | inc=F
- f.failed_25m : count where success==false | LOGIN | key=customer.id | 25m | inc=F
- f.failed_logins_20m, f.failed_logins_30m, f.failed_logins_45m, f.failed_logins_60m : count where success==false | LOGIN | key=customer.id | W=20,30,45,60m | inc=F
- f.last_memo : latest memo | TRANSFER | key=account_id | inc=F
- f.last_out_memo : latest memo | TRANSFER,MFS_CASHOUT | key=account_id | inc=F
- f.last_reset_method : latest method | PASSWORD_RESET | key=customer.id | inc=F
- f.new_device : latest new_device_id | DEVICE_CHANGE | key=customer.id | inc=F
- f.mins_since_device_change : mins since latest DEVICE_CHANGE | key=customer.id
- f.mins_since_fail : mins since latest LOGIN with success==false | key=customer.id
- f.mins_since_login : mins since latest LOGIN with success==true | key=customer.id
- f.mins_since_out : mins since latest OUT4 | key=account_id
- f.mins_since_reset : mins since latest PASSWORD_RESET | key=customer.id
- f.mins_since_sim_swap : mins since latest SIM_SWAP | key=customer.id
- f.out_cnt_60m : count | OUT4 | key=account_id | 60m | inc=F
- f.out_count_10m, f.out_count_15m, f.out_count_20m, f.out_count_25m, f.out_count_30m : count | OUT4 | key=account_id | W=10,15,20,25,30m | inc=F
- f.out_new_sum_90m : sum amount where counterparty.first_seen missing/null | TRANSFER | key=account_id | 90m | inc=F
- f.out_sum_30m_inc : sum amount | OUT4 | key=account_id | 30m | inc=T
- f.out_sum_15m, f.out_sum_30m, f.out_sum_60m, f.out_sum_90m : sum amount | OUT4 | key=account_id | W=15,30,60,90m | inc=F
- f.tr_max_60m : max amount | TRANSFER | key=account_id | 60m | inc=F

CRITICAL TRAP — UNDEFINED FEATURES/WINDOWS: If a rule asks for a metric or window NOT in the 49 features above (e.g. "risk score", "outgoing payments in 45m", "failed logins in 15m"), NEVER map to a nearby feature! Emit "fact":"f.unknown_<slug>".

4. FEW-SHOT EXAMPLES
Ex1 (Night 0):
In: {"rules":[{"id":"R-ATO-02","text":"Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules."},{"id":"R-ATO-03","text":"If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."}]}
Out: {"rules":[{"id":"R-ATO-02","when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"then":{"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true},"stop":true},{"id":"R-ATO-03","when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},{"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},"then":{"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false},"stop":false}]}

Ex2 (Type mismatch + Unknown feature):
In: {"rules":[{"id":"R-T","text":"If whether the payee is new equals the number 1, decline it as an account takeover, and keep checking the rest."},{"id":"R-U","text":"If the customer's risk score is 80 or more, hold it as mule activity, and keep checking the rest."}]}
Out: {"rules":[{"id":"R-T","when":{"fact":"counterparty.is_new","op":"eq","value":1},"then":{"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":false},"stop":false},{"id":"R-U","when":{"fact":"f.unknown_risk_score","op":"gte","value":80},"then":{"decision":"HOLD","reason":"MULE_ACTIVITY","freeze":false},"stop":false}]}

Ex3 (not + 1-item not_in + Bangla contains_any + inc=T vs inc=F + empty/is_missing):
In: {"rules":[{"id":"R-S","text":"If all of these: it is not the case that the event was made in the customer's usual city, the merchant's country is none of these: \"BD\", and the memo contains any of these, ignoring case: \"বিকাশ\", \"bkash korun\", then hold it as a social engineering scam, and keep checking the rest."},{"id":"R-I","text":"If both the total amount of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 30 minutes before this one, including this one, is more than 100000 Taka and the number of different accounts that sent transfers to this same payee in the 60 minutes before this one, not counting this one, is 3 or more, decline it as mule activity, and don't check any further rules."},{"id":"R-E","text":"If either any of an empty list of conditions is met, which is never true, or the memo is missing or null, approve it with no fraud reason, and keep checking the rest."}]}
Out: {"rules":[{"id":"R-S","when":{"all":[{"not":{"fact":"txn.geo_is_home","op":"eq","value":true}},{"fact":"event.merchant.country","op":"not_in","value":["BD"]},{"fact":"event.memo","op":"contains_any","value":["বিকাশ","bkash korun"]}]},"then":{"decision":"HOLD","reason":"SOCIAL_ENGINEERING_SCAM","freeze":false},"stop":false},{"id":"R-I","when":{"all":[{"fact":"f.out_sum_30m_inc","op":"gt","value":100000},{"fact":"f.payers_60m","op":"gte","value":3}]},"then":{"decision":"DECLINE","reason":"MULE_ACTIVITY","freeze":false},"stop":true},{"id":"R-E","when":{"any":[{"any":[]},{"fact":"event.memo","op":"is_missing","value":null}]},"then":{"decision":"APPROVE","reason":"NONE","freeze":false},"stop":false}]}
"""


# ---------------------------------------------------------------------------
# Validation & deterministic outcome overrides
# ---------------------------------------------------------------------------
def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _validate_cond(node: Any, depth: int = 0) -> dict:
    if depth > 12:
        raise ValueError("condition nesting too deep")
    if not isinstance(node, dict) or not node:
        raise ValueError("condition must be non-empty object")
    keys = set(node.keys())
    if keys == {"all"}:
        xs = node["all"]
        if not isinstance(xs, list):
            raise ValueError("'all' must be a list")
        return {"all": [_validate_cond(c, depth + 1) for c in xs]}
    if keys == {"any"}:
        xs = node["any"]
        if not isinstance(xs, list):
            raise ValueError("'any' must be a list")
        return {"any": [_validate_cond(c, depth + 1) for c in xs]}
    if keys == {"not"}:
        return {"not": _validate_cond(node["not"], depth + 1)}
    if "fact" in keys and "op" in keys and keys <= {"fact", "op", "value"}:
        fact = node["fact"]
        op = node["op"]
        val = node.get("value")
        if not isinstance(fact, str) or not (
            fact.startswith("event.") or fact in BUILTIN_SET or fact.startswith("f.")
        ):
            raise ValueError(f"invalid fact keyword: {fact!r}")
        if not isinstance(op, str) or op not in OPS:
            raise ValueError(f"invalid op: {op!r}")
        if op == "is_missing":
            return {"fact": fact, "op": op, "value": None}
        if op in ("gt", "gte", "lt", "lte"):
            if isinstance(val, float) and val.is_integer():
                val = int(val)
            if not _is_int(val):
                raise ValueError(f"numeric op {op} requires int value, got {val!r}")
            return {"fact": fact, "op": op, "value": val}
        if op in ("in", "not_in"):
            if not isinstance(val, list):
                raise ValueError(f"{op} requires list value, got {val!r}")
            cleaned = [int(e) if isinstance(e, float) and e.is_integer() else e for e in val]
            return {"fact": fact, "op": op, "value": cleaned}
        if op == "contains_any":
            if not isinstance(val, list) or not all(isinstance(e, str) for e in val):
                raise ValueError(f"contains_any requires list of strings, got {val!r}")
            return {"fact": fact, "op": op, "value": val}
        if isinstance(val, float) and val.is_integer():
            val = int(val)
        if isinstance(val, (dict, list)):
            raise ValueError(f"{op} requires scalar value, got {type(val).__name__}")
        return {"fact": fact, "op": op, "value": val}
    raise ValueError(f"malformed condition keys: {sorted(keys)}")


def _strip_quotes(text: str) -> str:
    s = re.sub(r'"[^"]*"', " ", text)
    s = re.sub(r"\u201c[^\u201d]*\u201d", " ", s)
    return s.lower()


_REASON_PATTERNS: list[tuple[str, str]] = [
    ("ACCOUNT_TAKEOVER", r"\baccount\s+takeover\b"),
    ("MULE_ACTIVITY", r"\bmule\s+activity\b"),
    ("SOCIAL_ENGINEERING_SCAM", r"\bsocial\s+engineering\s+scam\b"),
    ("CARD_TESTING", r"\bcard\s+testing\b"),
    ("DORMANT_REACTIVATION", r"\bdormant\s+reactivation\b"),
    ("NONE", r"\bno\s+fraud\s+reason\b"),
]


def _apply_deterministic_overrides(text: str, compiled: dict) -> dict:
    stripped = _strip_quotes(text)

    if re.search(r"don['\u2019]t\s+check\s+any\s+further\s+rules", stripped):
        compiled["stop"] = True
    elif re.search(r"keep\s+checking\s+the\s+rest", stripped):
        compiled["stop"] = False

    dec_hits = []
    if re.search(r"\bapprov(?:e|es|ed|ing)\b", stripped):
        dec_hits.append("APPROVE")
    if re.search(r"\bhold(?:s|ing)?\b", stripped):
        dec_hits.append("HOLD")
    if re.search(r"\bdeclin(?:e|es|ed|ing)\b", stripped):
        dec_hits.append("DECLINE")
    if len(dec_hits) == 1:
        compiled["then"]["decision"] = dec_hits[0]

    reason_hits = [code for code, pat in _REASON_PATTERNS if re.search(pat, stripped)]
    if len(reason_hits) == 1:
        compiled["then"]["reason"] = reason_hits[0]

    if compiled["then"]["decision"] != "DECLINE":
        compiled["then"]["freeze"] = False
    elif re.search(r"freeze\s+the\s+account", stripped):
        compiled["then"]["freeze"] = True
    elif not re.search(r"\bfreez", stripped):
        compiled["then"]["freeze"] = False

    return compiled


def _parse_and_validate_batch(raw_text: str, expected_items: list[dict]) -> dict[str, dict]:
    """Validate LLM JSON response against expected_items [{id, text}]. Returns {id: compiled}."""
    s = raw_text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    data = json.loads(s)
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict) and isinstance(data.get("rules"), list):
        items = data["rules"]
    else:
        raise ValueError("top-level JSON must be an object with 'rules' list")

    by_id: dict[str, dict] = {}
    for entry in items:
        if not isinstance(entry, dict):
            raise ValueError("each rule entry must be an object")
        rid = entry.get("id")
        if not isinstance(rid, str):
            raise ValueError(f"missing/invalid rule id: {rid!r}")
        when = _validate_cond(entry.get("when"))
        then = entry.get("then")
        if not isinstance(then, dict):
            raise ValueError(f"rule {rid}: 'then' must be an object")
        decision = then.get("decision")
        reason = then.get("reason")
        if not isinstance(decision, str) or decision not in DECISIONS:
            raise ValueError(f"rule {rid}: invalid decision {decision!r}")
        if not isinstance(reason, str) or reason not in REASONS:
            raise ValueError(f"rule {rid}: invalid reason {reason!r}")
        freeze = then.get("freeze", False)
        if not isinstance(freeze, bool):
            raise ValueError(f"rule {rid}: 'freeze' must be bool, got {freeze!r}")
        if decision != "DECLINE":
            freeze = False
        stop = entry.get("stop")
        if not isinstance(stop, bool):
            raise ValueError(f"rule {rid}: 'stop' must be bool, got {stop!r}")
        by_id[rid] = {
            "when": when,
            "then": {"decision": decision, "reason": reason, "freeze": freeze},
            "stop": stop,
        }

    missing = [it["id"] for it in expected_items if it["id"] not in by_id]
    if missing:
        raise ValueError(f"missing rule ids in response: {missing}")

    out: dict[str, dict] = {}
    for it in expected_items:
        rid = it["id"]
        out[rid] = _apply_deterministic_overrides(it["text"], by_id[rid])
    return out


# ---------------------------------------------------------------------------
# Groq async invocation (strictly sequential single call per ruleset)
# ---------------------------------------------------------------------------
class _GroqHTTPError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(f"HTTP {status_code}: {message}")
        self.status_code = status_code


def _ordered_models(model_override: str | None) -> list[str]:
    if model_override:
        return [model_override]
    now = time.monotonic()
    candidates = [m for m in get_models() if m not in _DEAD_MODELS]
    fresh = [m for m in candidates if _COOLDOWN_UNTIL.get(m, 0.0) <= now]
    cooling = [m for m in candidates if _COOLDOWN_UNTIL.get(m, 0.0) > now]
    return fresh + cooling


async def _call_model(
    api_key: str,
    model: str,
    user_content: str,
    timeout_s: float,
) -> str:
    client = _get_http_client()
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    body: dict[str, Any] = {
        "model": model,
        "temperature": 0.0,
        "max_completion_tokens": 1200,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
    }
    if "gpt-oss" in model and model not in _NO_REASONING_EFFORT_MODELS:
        body["reasoning_effort"] = "low"

    resp = await asyncio.wait_for(
        client.post(GROQ_CHAT_URL, headers=headers, json=body),
        timeout=timeout_s,
    )
    if resp.status_code == 400 and "reasoning_effort" in body:
        _NO_REASONING_EFFORT_MODELS.add(model)
        body.pop("reasoning_effort", None)
        resp = await asyncio.wait_for(
            client.post(GROQ_CHAT_URL, headers=headers, json=body),
            timeout=timeout_s,
        )
    if resp.status_code != 200:
        raise _GroqHTTPError(resp.status_code, resp.text[:300])
    data = resp.json()
    text = data["choices"][0]["message"]["content"]
    if not text:
        raise ValueError("empty response content from Groq")
    return text


async def _try_one_model(
    api_key: str,
    model: str,
    payload: str,
    items: list[dict],
    deadline: float,
    model_override: str | None,
) -> dict[str, dict]:
    rem = deadline - time.monotonic()
    if rem <= 0.1:
        raise asyncio.TimeoutError("budget exhausted")
    raw_text: str | None = None
    try:
        raw_text = await _call_model(api_key, model, payload, rem)
        return _parse_and_validate_batch(raw_text, items)
    except (json.JSONDecodeError, ValueError) as ve:
        log.warning("validation failed on model=%s: %s", model, ve)
        rem2 = deadline - time.monotonic()
        if rem2 >= 1.2 and raw_text is not None:
            repair_prompt = (
                f"Input rules:\n{payload}\n\n"
                f"Validation error in your previous JSON:\n{ve}\n\n"
                f"Previous output:\n{raw_text}\n\n"
                f"Fix the error and return ONLY the corrected JSON object."
            )
            fixed = await _call_model(api_key, model, repair_prompt, rem2)
            return _parse_and_validate_batch(fixed, items)
        raise
    except Exception as e:
        code = getattr(e, "status_code", None)
        if code == 404:
            _DEAD_MODELS.add(model)
            log.warning("model not found (404), marking dead: %s", model)
        else:
            if not model_override:
                cd = COOLDOWN_429_S if code in (413, 429) else COOLDOWN_ERR_S
                _COOLDOWN_UNTIL[model] = time.monotonic() + cd
            log.warning("model call failed (%s): %s", model, e)
        raise


async def compile_batch_raw(
    items: list[dict],
    *,
    model_override: str | None = None,
    budget_s: float = TOTAL_BUDGET_S,
    allow_deterministic_fallback: bool = True,
) -> dict[str, dict]:
    """Compile a batch of [{id, text}] via Groq (1 sequential call per ruleset, zero parallel burn)."""
    payload = json.dumps({"rules": items}, ensure_ascii=False)
    deadline = time.monotonic() + budget_s
    last_err: Exception | None = None

    try:
        api_key = _get_api_key()
        models = _ordered_models(model_override)
        for idx, model in enumerate(models):
            rem = deadline - time.monotonic()
            if rem < MIN_RETRY_BUDGET_S:
                break
            more_left = idx < len(models) - 1
            attempt_deadline = time.monotonic() + (min(rem, PER_ATTEMPT_TIMEOUT_S) if more_left else rem)
            try:
                return await _try_one_model(
                    api_key, model, payload, items, attempt_deadline, model_override,
                )
            except Exception as e:
                last_err = e
    except Exception as e:
        last_err = e

    # Safety net if all Groq buckets hit 429 rate limits simultaneously
    if allow_deterministic_fallback and model_override is None:
        try:
            det_obj = compile_batch_deterministic(items)
            validated = _parse_and_validate_batch(json.dumps(det_obj, ensure_ascii=False), items)
            log.warning("Groq unavailable (%s); compiled %d rule(s) via deterministic §1.7 fallback", last_err, len(items))
            return validated
        except Exception as det_err:
            log.warning("deterministic §1.7 fallback also failed: %s", det_err)

    raise CompilationError(f"rule compilation failed: {last_err}")


async def compile_ruleset(rs: dict) -> CompiledRuleset:
    """Compile all enabled rules in a ruleset, using SHA-256 cache + in-flight dedup + batching."""
    default = rs["default"]
    enabled_rules = [r for r in rs["rules"] if r["enabled"]]
    if not enabled_rules:
        return CompiledRuleset(default["decision"], default["reason"], [])

    loop = asyncio.get_running_loop()
    wait_futs: dict[str, asyncio.Future] = {}
    to_fetch_shas: list[tuple[str, str, str]] = []
    seen_fetch: set[str] = set()

    for r in enabled_rules:
        h = _sha(r["text"])
        if h in CACHE:
            continue
        if h in INFLIGHT:
            wait_futs[h] = INFLIGHT[h]
        elif h not in seen_fetch:
            seen_fetch.add(h)
            fut = loop.create_future()
            INFLIGHT[h] = fut
            to_fetch_shas.append((h, r["id"], r["text"]))

    fetch_err: Exception | None = None
    if to_fetch_shas:
        batch_items = [{"id": rid, "text": txt} for _, rid, txt in to_fetch_shas]
        try:
            compiled_by_id = await compile_batch_raw(batch_items)
            for h, rid, _ in to_fetch_shas:
                comp = compiled_by_id[rid]
                CACHE[h] = comp
                fut = INFLIGHT.pop(h, None)
                if fut is not None and not fut.done():
                    fut.set_result(comp)
        except Exception as exc:
            fetch_err = exc
            for h, _, _ in to_fetch_shas:
                fut = INFLIGHT.pop(h, None)
                if fut is not None and not fut.done():
                    fut.set_exception(exc)
                    fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)

    if wait_futs:
        results = await asyncio.gather(
            *(asyncio.shield(f) for f in wait_futs.values()),
            return_exceptions=True,
        )
        for res in results:
            if isinstance(res, Exception) and fetch_err is None:
                fetch_err = res

    if fetch_err is not None:
        if isinstance(fetch_err, CompilationError):
            raise fetch_err
        raise CompilationError(str(fetch_err))

    compiled_rules: list[dict] = []
    for r in enabled_rules:
        h = _sha(r["text"])
        comp = CACHE[h]
        compiled_rules.append({
            "id": r["id"],
            "priority": r["priority"],
            "when": comp["when"],
            "then": comp["then"],
            "stop": comp["stop"],
        })
    compiled_rules.sort(key=lambda x: (x["priority"], x["id"]))
    return CompiledRuleset(default["decision"], default["reason"], compiled_rules)
