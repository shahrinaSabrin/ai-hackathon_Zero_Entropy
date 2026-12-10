"""Night Watch HTTP service: GET /health, POST /decide."""
from __future__ import annotations

import json
import logging
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from .session import Store
from .validation import Invalid, validate

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("nightwatch")

app = FastAPI(title="Night Watch", docs_url=None, redoc_url=None, openapi_url=None)
store = Store()


def _json(status: int, body: dict) -> Response:
    return Response(content=json.dumps(body, ensure_ascii=False, separators=(",", ":")),
                    status_code=status, media_type="application/json")


@app.get("/health")
async def health() -> Response:
    return _json(200, {"status": "ok"})


@app.post("/decide")
async def decide(request: Request) -> Response:
    raw = await request.body()
    try:
        ev = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return _json(400, {"error": "MALFORMED_JSON"})
    try:
        validate(ev)
    except Invalid as e:
        return _json(400, {"error": e.code})
    status, body = await store.handle(ev)
    return _json(status, body)


@app.exception_handler(Exception)
async def on_error(request: Request, exc: Exception) -> Response:  # pragma: no cover
    log.exception("unhandled error")
    return JSONResponse({"error": "INTERNAL"}, status_code=500)
