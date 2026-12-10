"""WatchTower LimitShesh: deterministic fraud rule engine API."""
from __future__ import annotations

import logging
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .session import handle

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger("watchtower")

app = FastAPI(
    title="WatchTower LimitShesh",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.get("/health")
async def health():
    return JSONResponse(status_code=200, content={"status": "ok"})


@app.post("/decide")
async def decide(request: Request):
    try:
        raw = await request.body()
        status, body = await handle(raw)
        return JSONResponse(status_code=status, content=body)
    except Exception:
        log.exception("unhandled error in /decide")
        return JSONResponse(status_code=500, content={"error": "INTERNAL"})
