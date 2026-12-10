# WatchTower LimitShesh

A deterministic, real-time banking fraud rule engine API built for the Night Watch challenge (RUET CSE Fest 2K27, Byte City AI Hackathon). The service orders each simulated night's events, keeps per-session ledger state, compiles natural-English fraud rules into exact rule ASTs, and returns one synchronous decision per event.

## Tech Stack

| Area | Technology |
| --- | --- |
| Language | Python 3.11+ (developed on 3.14, deployed on 3.12) |
| Web framework | FastAPI |
| ASGI server | Uvicorn (single worker) |
| HTTP client | httpx (async) |
| Rule compiler LLM | Groq API (OpenAI-compatible chat completions) |
| Models | `openai/gpt-oss-20b` (primary), `qwen/qwen3.8-27b`, `openai/gpt-oss-120b` (fallbacks) |
| Testing | pytest, pytest-asyncio |
| Hosting | Render (Web Service, Starter plan, Singapore region) |
| Development tooling | Google Antigravity (agentic AI coding assistant), Git |

## API

| Method | Path | Description |
| --- | --- | --- |
| GET | `/health` | Returns `{"status": "ok"}` |
| POST | `/decide` | Accepts one event JSON object and returns one decision JSON object |

Error responses use the shape `{"error": "<CODE>"}`:

- `400`: `MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, `UNKNOWN_ACCOUNT`
- `409`: `PAYLOAD_MISMATCH`, `STALE_SEQ`
- `422`: `COMPILATION_FAILED` (only on `SESSION_START` and `RULES_UPDATE`)

## Architecture

```
app/
  main.py              FastAPI routes; parses the raw request body (no Pydantic models, so no framework 422s)
  validation.py        Ordered strict validation, canonical payloads, event sanitization
  session.py           Per-session state, idempotency cache, out-of-order buffer, gap-timeout sequencer
  engine.py            Condition evaluator and the 7-step decision pipeline
  features.py          8 built-in facts and 49 history features
  constants.py         Event schemas, enums, keyword table, feature specifications
  compiler.py          Async Groq rule compiler with caching, validation and model fallback
  fallback_compiler.py Deterministic parser for the desk conventions, used when the LLM is unavailable
tests/                 Unit, integration and Night 0 replay tests
scripts/               Model probe, live compiler test, deployed-service smoke test
```

### Key Behaviors

- **Ordering:** Each session has one async sequencer that processes events strictly in `seq` order. If a `seq` is still missing after `gap_timeout_ms`, the sequencer skips it, and a late copy gets `409 STALE_SEQ`.
- **Idempotency:** A duplicate `seq` with an identical payload gets the first stored response, even if the rules have changed since. A different payload for the same `seq` gets `409 PAYLOAD_MISMATCH`.
- **Validation:** Booleans are never accepted as integers. A `400` changes no state and does not take its `seq`'s turn. Unknown fields are ignored.
- **Pipeline:** Money in → frozen-account check → funds check → rule engine → hourly hold capacity → freeze → apply to the ledger and store.
- **Rules:** Rules run in `(priority, id)` order (code-point tie-break) and respect `stop`. When several rules match, `DECLINE > HOLD > APPROVE`. Reason codes keep evaluation order, drop duplicates and skip `NONE`.
- **Compiler efficiency:**
  - The LLM is called only for `SESSION_START` and `RULES_UPDATE`, and only for enabled rules not already in the cache.
  - All such rules in a ruleset go out in one batched request, and compiled rules are cached by SHA-256 of the rule text.
  - The total compile budget is capped at 5.8 s, inside the 8 s request timeout.

## Local Setup

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
copy .env.example .env    # then set GROQ_API_KEY
.venv\Scripts\python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

### Environment Variables

| Variable | Description | Default |
| --- | --- | --- |
| `GROQ_API_KEY` | Groq API key (required) | none |
| `GROQ_MODEL` | Primary model | `openai/gpt-oss-20b` |
| `GROQ_FALLBACK_MODELS` | Comma-separated fallback models | `qwen/qwen3.8-27b,openai/gpt-oss-120b` |
| `PORT` | Server port | `8000` |
| `LOG_LEVEL` | Logging level | `INFO` |

## Testing

```powershell
.venv\Scripts\python -m pytest -v                       # offline suite (cached rule ASTs)
$env:LIVE_GROQ='1'; .venv\Scripts\python -m pytest -v    # includes live Groq Night 0 replay
.venv\Scripts\python scripts/test_compiler_live.py      # 12 paraphrased trap rules against the live compiler
```

## Deployment (Render)

The repository includes `render.yaml` for Blueprint deployment.

1. Push the repository to GitHub.
2. In Render, create a new Blueprint (or Web Service) from the repository.
3. Set `GROQ_API_KEY` in the service environment variables.
4. Render runs the start command `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1` and uses `/health` for health checks.

The service must run as a single worker, because all session state is kept in memory.

To verify a deployment:

```powershell
python scripts/smoke_test_live.py https://<your-service>.onrender.com
```

## References

- `Night_Watch_Problem_Statement.pdf`: API contract, bank mechanics, scoring
- `Night_Watch_Rule_Language.pdf`: rule language, desk conventions, keyword table
- `Night_Watch_Night_0.json`: practice night with the expected response to every delivery
