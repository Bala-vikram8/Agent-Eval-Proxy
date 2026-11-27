"""AgentEval proxy.

Forwards OpenAI compatible requests to UPSTREAM_BASE and records every
POST /v1/chat/completions call, streamed or not, in Postgres. Recording happens after the
response is on its way to the caller and can never fail the request.
"""
import hmac
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import anyio
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from store import TraceStore
from streaming import StreamAccumulator

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("agenteval.proxy")
logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per upstream call otherwise

DEFAULT_UPSTREAM = "https://api.openai.com"
UPSTREAM_BASE = os.getenv("UPSTREAM_BASE", DEFAULT_UPSTREAM).rstrip("/")
# OPENAI_API_KEY is only used for the real OpenAI endpoint, so pointing UPSTREAM_BASE
# somewhere else can never leak it. Other upstreams take UPSTREAM_API_KEY.
UPSTREAM_API_KEY = os.getenv("UPSTREAM_API_KEY") or (
    os.getenv("OPENAI_API_KEY") if UPSTREAM_BASE == DEFAULT_UPSTREAM else None
)
# Shared secret callers present as their API key. The proxy runs in one of two modes:
#   inject       it holds an upstream key, swaps it in for the caller's, and therefore
#                requires PROXY_API_KEY, because a proxy that injects a key for anonymous
#                callers is an open relay billed to whoever owns that key;
#   pass through it holds no upstream key and forwards the caller's own Authorization.
# A proxy key without an upstream key is refused: the caller sends one Authorization
# header, which cannot be both the proxy secret and the upstream key.
PROXY_API_KEY = os.getenv("PROXY_API_KEY") or None
if UPSTREAM_API_KEY and not PROXY_API_KEY:
    raise SystemExit(
        "PROXY_API_KEY is not set but the proxy holds an upstream key (UPSTREAM_API_KEY or OPENAI_API_KEY). "
        "That would make every caller's request billable to that key. Set PROXY_API_KEY."
    )
if PROXY_API_KEY and not UPSTREAM_API_KEY:
    raise SystemExit(
        "PROXY_API_KEY is set but the proxy holds no upstream key, so there is nothing to swap it for. "
        "Set UPSTREAM_API_KEY (or OPENAI_API_KEY for api.openai.com), or unset PROXY_API_KEY to pass "
        "callers' own keys through."
    )
for _name, _value in (("PROXY_API_KEY", PROXY_API_KEY), ("UPSTREAM_API_KEY", UPSTREAM_API_KEY)):
    if _value and not _value.isascii():
        raise SystemExit(f"{_name} must be ASCII: HTTP credentials cannot carry other characters.")
DATABASE_URL = os.environ["DATABASE_URL"]
# Largest request body accepted, in bytes. Agents resend their whole history every turn,
# so this is generous; anything bigger is refused with 413 before it is read into memory.
MAX_BODY_BYTES = int(os.getenv("MAX_BODY_BYTES", str(4 * 1024 * 1024)))
# Redact stored traces (see redact.py). REDACT_TRACES=0 turns it off.
REDACT_TRACES = os.getenv("REDACT_TRACES", "1") != "0"

# An agent sets this header once per run; every call of that run lands with the same run_id.
RUN_ID_HEADER = "x-run-id"
RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

# Connection level headers are never forwarded. Authorization is rebuilt below, and the
# run id is consumed here rather than sent upstream.
DROP_REQUEST_HEADERS = {
    "host", "content-length", "connection", "keep-alive", "proxy-connection",
    "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade",
    "accept-encoding", "authorization", RUN_ID_HEADER,
}
# httpx already decoded the body, so length and encoding headers no longer apply.
DROP_RESPONSE_HEADERS = {
    "content-length", "content-encoding", "transfer-encoding", "connection", "keep-alive",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.http = httpx.AsyncClient(
        timeout=httpx.Timeout(300.0, connect=10.0),
        limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
    )
    app.state.store = TraceStore(DATABASE_URL, redact=REDACT_TRACES)
    log.info("forwarding to %s, mode %s, redaction %s, body limit %d bytes",
             UPSTREAM_BASE, "inject (proxy key required)" if PROXY_API_KEY else "pass through (callers' own keys)",
             "on" if REDACT_TRACES else "off", MAX_BODY_BYTES)
    yield
    await app.state.http.aclose()
    app.state.store.close()


app = FastAPI(title="AgentEval Proxy", lifespan=lifespan)


@app.get("/health")
async def health():
    return {"status": "ok"}


def error_response(status_code: int, message: str, error_type: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {"message": message, "type": error_type}})


def upstream_authorization(incoming: str | None) -> tuple[bool, str | None]:
    """Decide which Authorization header goes upstream. Returns (allowed, header)."""
    if incoming is not None and not incoming.isascii():
        # HTTP credentials are ASCII by definition. Anything else is a 401 in every mode,
        # never a 500 from a comparison or an encoding step further down.
        return False, None
    if PROXY_API_KEY:
        expected = f"Bearer {PROXY_API_KEY}".encode("ascii")
        if not hmac.compare_digest((incoming or "").encode("ascii"), expected):
            return False, None
    if UPSTREAM_API_KEY:
        return True, f"Bearer {UPSTREAM_API_KEY}"
    # No key configured on the proxy: pass the caller's own key through.
    return True, incoming


def forwarded_headers(request: Request, authorization: str | None) -> list[tuple[bytes, bytes]]:
    """Request headers as raw bytes, minus the dropped ones, plus the rebuilt Authorization.
    Bytes go upstream byte for byte; str values would be re-encoded as ASCII by httpx and
    crash on anything else."""
    headers = [(name, value) for name, value in request.headers.raw
               if name.decode("latin-1").lower() not in DROP_REQUEST_HEADERS]
    if authorization is not None:
        headers.append((b"authorization", authorization.encode("ascii")))
    return headers


def run_id_from(request: Request) -> str | None:
    value = request.headers.get(RUN_ID_HEADER)
    if not value:
        return None
    if RUN_ID_PATTERN.match(value):
        return value
    log.warning("ignoring %s header that is not 1 to 128 characters of [A-Za-z0-9._:-]", RUN_ID_HEADER)
    return None


async def read_body(request: Request, limit: int) -> bytes | None:
    """Read the body up to the limit. Returns None when it is too large, without buffering
    more than the limit."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        return None
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def ms_since(start: float, end: float | None = None) -> int:
    return int(((end if end is not None else time.perf_counter()) - start) * 1000)


def parse_json(raw: bytes):
    try:
        return json.loads(raw)
    except ValueError:
        return None


def apply_usage(record: dict, usage: dict | None) -> None:
    usage = usage or {}
    record["prompt_tokens"] = usage.get("prompt_tokens")
    record["completion_tokens"] = usage.get("completion_tokens")
    record["total_tokens"] = usage.get("total_tokens")


@app.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy(path: str, request: Request):
    allowed, authorization = upstream_authorization(request.headers.get("authorization"))
    if not allowed:
        return error_response(401, "Missing or invalid proxy API key.", "invalid_request_error")

    body = await read_body(request, MAX_BODY_BYTES)
    if body is None:
        return error_response(413, f"Request body exceeds {MAX_BODY_BYTES} bytes.", "invalid_request_error")
    headers = forwarded_headers(request, authorization)

    # Only chat completions are recorded. Everything else is forwarded untouched.
    record = None
    hide_usage_chunk = False
    if request.method == "POST" and path == "chat/completions":
        payload = parse_json(body)
        if isinstance(payload, dict):
            streamed = payload.get("stream") is True
            record = {"model": payload.get("model"), "messages": payload.get("messages"),
                      "streamed": streamed, "run_id": run_id_from(request)}
            if streamed:
                # Ask upstream for token usage at the end of the stream. If the caller did not
                # ask for it, the extra chunk is filtered out before the caller sees it.
                options = payload.get("stream_options")
                if not isinstance(options, dict):
                    options = {}
                if not options.get("include_usage"):
                    hide_usage_chunk = True
                    payload["stream_options"] = {**options, "include_usage": True}
                    body = json.dumps(payload).encode()

    url = f"{UPSTREAM_BASE}/v1/{path}"
    if request.url.query:
        url = f"{url}?{request.url.query}"

    # Wall clock for the trace, monotonic clock for the latency: both taken at the same instant.
    start = time.perf_counter()
    if record is not None:
        record["started_at"] = datetime.now(timezone.utc)
    upstream_request = app.state.http.build_request(request.method, url, headers=headers, content=body)
    try:
        upstream = await app.state.http.send(upstream_request, stream=True)
    except httpx.HTTPError as exc:
        return upstream_failed(exc, record, start)

    response_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in DROP_RESPONSE_HEADERS}
    request_id = upstream.headers.get("x-request-id") or uuid.uuid4().hex

    if record is not None and record["streamed"] and upstream.status_code == 200:
        record.update(status_code=200, request_id=request_id)
        return StreamingResponse(
            relay_stream(upstream, record, StreamAccumulator(hide_usage_chunk), start),
            status_code=200,
            headers=response_headers,
        )

    try:
        content = await upstream.aread()
    except httpx.HTTPError as exc:
        return upstream_failed(exc, record, start)
    finally:
        await upstream.aclose()

    if record is not None:
        record.update(status_code=upstream.status_code, latency_ms=ms_since(start), request_id=request_id)
        data = parse_json(content)
        if isinstance(data, dict):
            record["response"] = data
            apply_usage(record, data.get("usage"))
            choices = data.get("choices") or []
            if choices:
                record["tool_calls"] = (choices[0].get("message") or {}).get("tool_calls")
        else:
            record["response"] = {"raw_body": content[:2000].decode("utf-8", "replace")}
        app.state.store.submit(record)

    return Response(content=content, status_code=upstream.status_code, headers=response_headers)


def upstream_failed(exc: Exception, record: dict | None, start: float) -> JSONResponse:
    """Upstream could not be reached or dropped the connection: answer 502 and log it."""
    log.warning("upstream request failed: %r", exc)
    if record is not None:
        record.update(status_code=502, latency_ms=ms_since(start), request_id=uuid.uuid4().hex,
                      response={"proxy_error": f"{type(exc).__name__}: {exc}"})
        app.state.store.submit(record)
    return error_response(502, f"Upstream request failed: {type(exc).__name__}", "proxy_error")


async def relay_stream(upstream: httpx.Response, record: dict, acc: StreamAccumulator, start: float):
    """Forward events as they arrive, then log the rebuilt completion.

    The 200 status has already been sent to the caller when this runs, so an upstream that
    fails afterwards cannot change what the caller sees in the status line. The trace does
    not inherit that 200. Three failures are recognised, all recorded as 502 with the
    reason and the partial reply kept:
      * the connection drops (httpx raises): the exception is re-raised so the caller's
        connection is cut instead of ending in a stream that silently stops short;
      * the upstream sends an error event inside the stream (the OpenAI client raises on it);
      * the stream ends cleanly before the reply finished, with no finish_reason or [DONE].
    A caller hanging up is none of these: the generator is cancelled, the row keeps 200 and
    stream_completed false.
    """
    upstream_error = None
    ended_normally = False
    try:
        async for chunk in upstream.aiter_bytes():
            for event in acc.feed(chunk, time.perf_counter()):
                yield event
        rest = acc.flush()
        if rest:
            yield rest
        ended_normally = True
    except Exception as exc:  # noqa: BLE001  cancellation is a BaseException and passes through
        upstream_error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        response = acc.response()
        failure = upstream_error
        if failure is None and ended_normally:
            if acc.error is not None:
                failure = "upstream sent an error event: " + json.dumps(acc.error)[:300]
            elif not acc.completed:
                failure = "upstream ended the stream before the reply finished (no finish_reason, no [DONE])"
        if failure is not None:
            log.warning("upstream failed mid stream: %s", failure)
            response["proxy_error"] = failure
            record["status_code"] = 502
        record.update(
            response=response,
            tool_calls=acc.tool_calls or None,
            latency_ms=ms_since(start),
            ttft_ms=ms_since(start, acc.first_token_at) if acc.first_token_at else None,
        )
        apply_usage(record, acc.usage)
        app.state.store.submit(record)
        with anyio.CancelScope(shield=True):
            await upstream.aclose()
