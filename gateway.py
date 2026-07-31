"""
gateway.py
------------------------------------------------------------------
A firewall/proxy layer sitting IN FRONT of the real backend (main.py).
The frontend talks to THIS service (port 8080), never directly to
main.py (port 8000). main.py should be configured to only accept
connections from localhost (127.0.0.1), so nothing can bypass this
gateway even by hitting port 8000 directly from another machine.

What this enforces, before anything reaches your real business logic:
  1. Origin allowlist - only requests claiming to come from your
     actual frontend are forwarded
  2. Rate limiting - per-IP sliding window, protects against a
     runaway frontend loop or abuse hammering your Databricks warehouse
  3. Request size limit - rejects abnormally large request bodies
  4. Logs every blocked attempt, so you have a real record

Run with:
    uvicorn gateway:app --reload --port 8080

Then point your frontend's API_BASE at http://localhost:8080 instead
of :8000.
"""

import time
import logging
from collections import defaultdict, deque

import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("gateway")

app = FastAPI(title="InsuranceFlow Gateway")

REAL_BACKEND = "http://127.0.0.1:8000"
ALLOWED_ORIGINS = {"http://localhost:3000"}

# Rate limiting config: max N requests per IP per window
RATE_LIMIT_MAX_REQUESTS = 30
RATE_LIMIT_WINDOW_SECONDS = 60
MAX_REQUEST_BYTES = 10_000  # reject anything unusually large

_request_log: dict[str, deque] = defaultdict(deque)


def _is_rate_limited(client_ip: str) -> bool:
    now = time.time()
    history = _request_log[client_ip]

    # Drop anything older than the window
    while history and now - history[0] > RATE_LIMIT_WINDOW_SECONDS:
        history.popleft()

    if len(history) >= RATE_LIMIT_MAX_REQUESTS:
        return True

    history.append(now)
    return False


@app.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def gateway_proxy(request: Request, full_path: str):
    client_ip = request.client.host if request.client else "unknown"

    # 1. Origin check (skip for OPTIONS preflight, browsers handle that separately)
    origin = request.headers.get("origin")
    if request.method != "OPTIONS" and origin and origin not in ALLOWED_ORIGINS:
        logger.warning(f"BLOCKED - disallowed origin '{origin}' from {client_ip}")
        raise HTTPException(status_code=403, detail="Origin not allowed")

    # 2. Rate limit check
    if _is_rate_limited(client_ip):
        logger.warning(f"BLOCKED - rate limit exceeded for {client_ip}")
        raise HTTPException(status_code=429, detail="Too many requests - slow down")

    # 3. Body size check
    body = await request.body()
    if len(body) > MAX_REQUEST_BYTES:
        logger.warning(f"BLOCKED - oversized request ({len(body)} bytes) from {client_ip}")
        raise HTTPException(status_code=413, detail="Request too large")

    # 4. Forward the request to the real backend
    # Timeout increased to 120s (from 60s) - the Genie-then-Gemini fallback
    # chain can genuinely take this long: Genie has to fail first, THEN
    # Gemini gets tried, and both involve real external API calls.
    async with httpx.AsyncClient() as client:
        try:
            resp = await client.request(
                method=request.method,
                url=f"{REAL_BACKEND}/{full_path}",
                headers={k: v for k, v in request.headers.items() if k.lower() != "host"},
                content=body,
                timeout=120.0,
            )
        except httpx.ConnectError:
            logger.error("Could not reach the real backend - is it running on port 8000?")
            raise HTTPException(status_code=502, detail="Backend unreachable")

    return JSONResponse(
        status_code=resp.status_code,
        content=resp.json() if resp.content else {},
        headers={"Access-Control-Allow-Origin": origin or "*",
                 "Access-Control-Allow-Methods": "*",
                 "Access-Control-Allow-Headers": "*"},
    )


@app.options("/{full_path:path}")
async def gateway_options(full_path: str):
    """Handle CORS preflight requests directly at the gateway."""
    return JSONResponse(
        status_code=200,
        content={},
        headers={"Access-Control-Allow-Origin": "http://localhost:3000",
                 "Access-Control-Allow-Methods": "*",
                 "Access-Control-Allow-Headers": "*"},
    )
