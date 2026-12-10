"""Stdlib-only smoke test replaying Night_Watch_Night_0.json against any live HTTPS/HTTP URL.

Usage:
    python scripts/smoke_test_live.py https://your-service.onrender.com
    python scripts/smoke_test_live.py http://127.0.0.1:8000 --session-suffix demo1
"""
from __future__ import annotations

import argparse
import concurrent.futures
import copy
import json
import secrets
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NIGHT_0_PATH = ROOT / "Night_Watch_Night_0.json"


def _http_json(method: str, url: str, payload: dict | None = None, timeout: float = 8.0) -> tuple[int, dict, float]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as he:
        status = he.code
        raw = he.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except Exception:
            body = {"_raw": raw}
    return status, body, time.monotonic() - t0


def _compare(delivery: dict, status: int, got: dict, dt: float) -> list[str]:
    errs: list[str] = []
    seq = delivery["event"]["seq"]
    exp_status = delivery["status"]
    exp_body = delivery["body"]
    if status != exp_status:
        errs.append(f"seq={seq}: status {status} != {exp_status} (body={got})")
        return errs
    for k, v in exp_body.items():
        if k == "explanation":
            if not isinstance(got.get("explanation"), str) or not got["explanation"]:
                errs.append(f"seq={seq}: missing/empty explanation")
            continue
        if k not in got:
            errs.append(f"seq={seq}: missing key {k}")
        elif got[k] != v:
            errs.append(f"seq={seq}: {k} got {got[k]!r} != expected {v!r}")
    extra = set(got.keys()) - set(exp_body.keys()) - {"explanation"}
    if extra:
        errs.append(f"seq={seq}: unexpected extra keys {sorted(extra)}")
    return errs


def main() -> int:
    ap = argparse.ArgumentParser(description="Replay Night 0 against a live WatchTower deployment.")
    ap.add_argument("base_url", help="Service base URL, e.g. https://watchtower-limitshesh.onrender.com")
    ap.add_argument("--session-suffix", default=None, help="Suffix appended to S-014 (default random hex)")
    ap.add_argument("--timeout", type=float, default=8.0, help="Per-request HTTP timeout in seconds")
    args = ap.parse_args()

    base = args.base_url.rstrip("/")
    suffix = args.session_suffix or secrets.token_hex(4)
    new_sid = f"S-014-{suffix}"

    print(f"Target: {base}  session_id: {new_sid}")
    hs, hb, hdt = _http_json("GET", f"{base}/health", timeout=30.0)
    if hs != 200 or hb != {"status": "ok"}:
        print(f"FAIL /health -> {hs} {hb} ({hdt:.2f}s)")
        return 1
    print(f"PASS /health -> 200 {hb} ({hdt:.2f}s)")

    data = json.loads(NIGHT_0_PATH.read_text(encoding="utf-8"))
    deliveries = copy.deepcopy(data["deliveries"])
    for d in deliveries:
        d["event"]["session_id"] = new_sid
    waves = data.get("waves", [])

    failures: list[str] = []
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

            def _send_delayed(ev, delay_s):
                if delay_s:
                    time.sleep(delay_s)
                return _http_json("POST", f"{base}/decide", ev, timeout=args.timeout)

            with concurrent.futures.ThreadPoolExecutor(max_workers=len(order)) as pool:
                futs = [
                    (seq, pool.submit(_send_delayed, by_seq[seq]["event"], idx * 0.03))
                    for idx, seq in enumerate(order)
                ]
                for seq, fut in futs:
                    st, body, dt = fut.result()
                    errs = _compare(by_seq[seq], st, body, dt)
                    tag = "PASS" if not errs else "FAIL"
                    print(f"{tag} seq={seq} (ooo) {by_seq[seq]['event']['type']} -> {st} {body.get('decision', body.get('error'))} ({dt:.2f}s)")
                    failures.extend(errs)
        else:
            st, body, dt = _http_json("POST", f"{base}/decide", d["event"], timeout=args.timeout)
            errs = _compare(d, st, body, dt)
            tag = "PASS" if not errs else "FAIL"
            seq = d["event"]["seq"]
            print(f"{tag} seq={seq} {d['event']['type']} -> {st} {body.get('decision', body.get('error'))} ({dt:.2f}s)")
            failures.extend(errs)
            i += 1

    if failures:
        print("\nFAILURES:")
        for f in failures:
            print("  -", f)
        return 1
    print("\nALL NIGHT 0 CHECKS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
