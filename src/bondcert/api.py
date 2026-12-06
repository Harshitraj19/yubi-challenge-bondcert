"""HTTP API (FastAPI). Every error is a typed JSON object; the engine never returns a guess.

Pricing is CPU-bound and synchronous, so every handler reads the body on the event loop and then
runs the engine in Starlette's worker thread pool: a slow request (a 20 000-bond batch, a 4096-bit
interval escalation) never blocks ``/health`` or other clients. The engine is thread-safe (pure
functions, immutable cached schedules, thread-local interval contexts; see the parallel tests).
"""

from __future__ import annotations

import json
from importlib import resources
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import ENGINE_ID, __version__, service
from .audit import run_audit
from .daycount import DayCount
from .errors import BondCertError, ValidationError
from .terms import BUSINESS_DAY_RULES, COMPOUNDING_ALLOWED

MAX_BODY_BYTES = 8 * 1024 * 1024
STATIC_DIR = Path(str(resources.files("bondcert").joinpath("static")))

app = FastAPI(
    title="BondCert",
    version=__version__,
    description="High-precision bond pricing. Every price carries a verifiable certificate.",
)


@app.exception_handler(BondCertError)
async def _typed_error(_: Request, exc: BondCertError) -> JSONResponse:
    return JSONResponse(exc.to_dict(), status_code=422)


@app.exception_handler(RequestValidationError)
async def _query_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    fields = [".".join(str(p) for p in e.get("loc", ())) for e in exc.errors()]
    return JSONResponse(
        ValidationError("invalid request parameters", fields=fields).to_dict(), status_code=422
    )


@app.exception_handler(StarletteHTTPException)
async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = "NOT_FOUND" if exc.status_code == 404 else "HTTP_ERROR"
    return JSONResponse(
        {"error": {"code": code, "message": str(exc.detail), "details": {}}}, status_code=exc.status_code
    )


@app.exception_handler(Exception)
async def _unexpected(_: Request, exc: Exception) -> JSONResponse:
    # Fail closed: an unexpected internal error is reported as such and never as a price.
    return JSONResponse(
        {"error": {"code": "INTERNAL_ERROR", "message": "unexpected internal error", "details": {}}},
        status_code=500,
    )


async def _body(request: Request) -> Any:
    """Read and parse the JSON body, enforcing the size cap while streaming (never buffering more)."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise ValidationError("request body too large", limit_bytes=MAX_BODY_BYTES)
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise ValidationError("request body too large", limit_bytes=MAX_BODY_BYTES)
        chunks.append(chunk)
    raw = b"".join(chunks)
    try:
        return json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ValidationError("body is not valid JSON") from exc


def _flag(request: Request, name: str) -> bool:
    return request.query_params.get(name, "").lower() in ("1", "true", "yes")


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "engine": ENGINE_ID}


@app.get("/v1/conventions")
def conventions() -> dict[str, Any]:
    return {
        "day_counts": [d.value for d in DayCount],
        "business_day_rules": list(BUSINESS_DAY_RULES),
        "calendars": ["WEEKENDS_ONLY", "IN_SAMPLE_FIXED"],
        "frequencies": [1, 2, 4, 12],
        "compounding": ["periodic", *COMPOUNDING_ALLOWED],
        "coupon_types": ["fixed", "zero", "step_up"],
        "rounding": "HALF_UP",
    }


@app.get("/v1/samples")
def samples() -> Any:
    return json.loads(resources.files("bondcert").joinpath("data/sample_portfolio.json").read_text())


@app.post("/v1/price")
async def price(request: Request) -> dict[str, Any]:
    return await run_in_threadpool(service.price, await _body(request), verify=_flag(request, "verify"))


@app.post("/v1/price/batch")
async def price_batch(request: Request) -> dict[str, Any]:
    results = await run_in_threadpool(
        service.price_batch, await _body(request), detail=_flag(request, "detail"),
        verify=_flag(request, "verify"), budget_s=service.BATCH_BUDGET_S,
    )
    errors = sum(1 for r in results if "error" in r)
    return {"count": len(results), "errors": errors, "results": results}


@app.post("/v1/yield")
async def solve_yield(request: Request) -> dict[str, Any]:
    return await run_in_threadpool(service.solve, await _body(request))


@app.post("/v1/chart/price-yield")
async def chart_price_yield(request: Request) -> dict[str, Any]:
    return await run_in_threadpool(service.price_yield_curve, await _body(request))


@app.post("/v1/chart/timeline")
async def chart_timeline(request: Request) -> dict[str, Any]:
    return await run_in_threadpool(service.timeline, await _body(request))


@app.post("/v1/zspread")
async def zspread(request: Request) -> dict[str, Any]:
    return await run_in_threadpool(service.zspread, await _body(request))


@app.post("/v1/demand")
async def demand(request: Request) -> dict[str, Any]:
    return await run_in_threadpool(service.demand, await _body(request))


@app.post("/v1/lab/diff")
async def lab_diff(request: Request) -> dict[str, Any]:
    body = await _body(request)
    if not isinstance(body, dict) or "request" not in body or "patch" not in body:
        raise ValidationError("body must be {\"request\": {...}, \"patch\": {...}}")
    return await run_in_threadpool(service.lab_diff, body["request"], body["patch"])


@app.get("/v1/audit")
def audit(n: int = 300, seed: int = 20260606) -> dict[str, Any]:
    if not 1 <= n <= 5000:
        raise ValidationError("n must be in [1, 5000] over HTTP (use the CLI for larger runs)", field="n")
    return run_audit(n, seed)


@app.get("/v1/bench")
def bench() -> dict[str, Any]:
    from .bench import quick_bench

    return quick_bench()


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
