"""Probe active Groq models and benchmark Night 0 R-2 compile accuracy, latency, and token usage."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import compiler
from tests.conftest import NIGHT_0_PATH, NIGHT_0_R_ATO_02_AST, NIGHT_0_R_ATO_03_AST


async def main() -> None:
    compiler.load_dotenv()
    api_key = os.environ.get("GROQ_API_KEY", "").strip()
    if not api_key:
        print("ERROR: GROQ_API_KEY not set in environment or .env")
        sys.exit(1)

    configured = compiler.get_models()
    print("=== Configured Groq models (lightest first) ===")
    print(configured)

    data = json.loads(NIGHT_0_PATH.read_text(encoding="utf-8"))
    r2_rules = [
        {"id": r["id"], "text": r["text"]}
        for d in data["deliveries"]
        if d["event"]["type"] == "RULES_UPDATE"
        for r in d["event"]["rules"]["rules"]
        if r["enabled"]
    ]
    expected = {"R-ATO-02": NIGHT_0_R_ATO_02_AST, "R-ATO-03": NIGHT_0_R_ATO_03_AST}

    print("\n=== Benchmarking Night 0 R-2 compile on configured Groq models ===")
    for model in configured:
        t0 = time.monotonic()
        try:
            res = await compiler.compile_batch_raw(
                r2_rules, model_override=model, budget_s=8.0, allow_deterministic_fallback=False,
            )
            dt = time.monotonic() - t0
            exact = res == expected
            print(f"  OK  {model:30s} {dt:.2f}s  exact_match={exact}")
            if not exact:
                print("    GOT:", json.dumps(res, ensure_ascii=False))
                print("    EXP:", json.dumps(expected, ensure_ascii=False))
        except Exception as e:
            dt = time.monotonic() - t0
            print(f"  ERR {model:30s} {dt:.2f}s  {str(e)[:150]}")


if __name__ == "__main__":
    asyncio.run(main())
