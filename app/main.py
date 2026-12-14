"""FastAPI entrypoint. Run: uvicorn app.main:app --port 8000
Serves the static frontend at / and the JSON API under /api.

Workspaces are per-session. POST /api/import/github (public repo URL),
POST /api/import/zip (multipart file upload), POST /api/import/sample
(bundled sample_repo) and POST /api/index (local path, local runs)
each create a new workspace and return its unique ``source_id`` - the
only response that ever contains it. Clients send it back in the
``X-Source-Id`` header on ask/workspace/file/evaluate (JSON/query
``source_id`` still accepted for backward compatibility; conflicting
values are a 400). Absent/unknown/expired ids get 409
``workspace_expired``: no other session's workspace is ever served and
the sample is never silently substituted. Review needs no source and
echoes none; health leaks no source information. Workspaces idle-expire
(30 min) and are LRU-capped (20) per instance, so serverless instance
churn also surfaces as ``workspace_expired`` and a re-import prompt.

Public demo (PUBLIC_DEMO=1, set by vercel.json together with
DATABASE_URL=:memory: and LLM_PROVIDER=gemini): local-path indexing is
restricted to the bundled sample_repo, API docs/OpenAPI are disabled,
storage/cache are forced in-memory, and review diffs are capped at
20,000 chars.

Abuse controls (ASGI middleware, before routing/parsing): request
bodies are capped (~11 MB, Content-Length and streamed bytes alike,
413 ``request_too_large``) and per-IP token buckets rate-limit
imports, ask, evaluate and review (429 ``rate_limited``). The client
IP is ``request.client`` unless TRUST_PROXY=1 or PUBLIC_DEMO=1, in
which case the first ``X-Forwarded-For`` entry is used - only enable
that behind a proxy that strips/overwrites the header (the hosted
platform proxy does; without it every visitor would share the proxy's
bucket). RATE_LIMIT_ENABLED=0 disables buckets for local tests.
Security headers (CSP with frame-ancestors 'none', nosniff,
no-referrer, frame denial) are set on every response.

Auth: when APP_API_KEY is set, every /api endpoint except /api/health
requires a matching ``X-API-Key`` header (constant-time byte compare).
Without APP_API_KEY the API is unauthenticated, local/public-demo use
only. There is deliberately no CORS middleware: the frontends are
same-origin (static) or proxied (Vite dev server).
"""
import hmac
import ipaddress
import json
import math
import os
import threading
import time

from fastapi import (Body, Depends, FastAPI, File, Header, HTTPException,
                     Query, UploadFile)
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .importer import ImportFailure
from .service import CodebaseService

service = CodebaseService()
_public_demo = service.config.public_demo
app = FastAPI(
    title="Codebase AI", version="2.0.0",
    # Fail closed hosted: no interactive docs or schema in public demo.
    docs_url=None if _public_demo else "/docs",
    redoc_url=None if _public_demo else "/redoc",
    openapi_url=None if _public_demo else "/openapi.json")
FRONTEND = os.path.join(os.path.dirname(__file__), "..", "frontend")

_SOURCE_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"

# bucket -> (burst capacity, refill tokens per second)
_RATE_LIMITS = {
    "import": (20, 10 / 60),
    "ask": (30, 30 / 60),
    "evaluate": (10, 5 / 60),
    "review": (20, 20 / 60),
}
_DOCS_PATHS = {"/docs", "/redoc", "/openapi.json",
               "/docs/oauth2-redirect"}
_CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; font-src 'self'; "
        "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
        "form-action 'self'")


class _TokenBuckets:
    """In-process per-(IP, bucket) token buckets, thread-safe."""

    def __init__(self):
        self._state = {}  # (ip, bucket) -> [tokens, last_monotonic]
        self._lock = threading.Lock()

    def reset(self):
        with self._lock:
            self._state.clear()

    def take(self, ip, bucket):
        """Consume one token; return 0 or Retry-After seconds."""
        capacity, refill = _RATE_LIMITS[bucket]
        now = time.monotonic()
        with self._lock:
            if len(self._state) > 10000:
                # Bound memory under IP churn: drop full/idle entries.
                self._state = {
                    k: v for k, v in self._state.items()
                    if now - v[1] < 3600}
            tokens, last = self._state.get((ip, bucket),
                                           (capacity, now))
            tokens = min(capacity, tokens + (now - last) * refill)
            if tokens >= 1:
                self._state[(ip, bucket)] = [tokens - 1, now]
                return 0
            self._state[(ip, bucket)] = [tokens, now]
            return max(1, math.ceil((1 - tokens) / refill))


rate_limiter = _TokenBuckets()
app.state.rate_limiter = rate_limiter


def reset_rate_limits():
    """Clear all buckets (tests / local runs)."""
    rate_limiter.reset()


def _bucket_for(method, path):
    if method != "POST":
        return None
    if path.startswith("/api/import/") or path == "/api/index":
        return "import"
    if path == "/api/ask":
        return "ask"
    if path == "/api/evaluate":
        return "evaluate"
    if path == "/api/review":
        return "review"
    return None


def _client_ip(scope, headers):
    client = scope.get("client")
    direct = client[0] if client else "unknown"
    if service.config.trust_proxy or service.config.public_demo:
        forwarded = headers.get("x-forwarded-for", "")
        first = forwarded.split(",")[0].strip()
        try:
            return str(ipaddress.ip_address(first))
        except ValueError:
            return direct
    return direct


class SecurityMiddleware:
    """Pure ASGI: docs lockout, body cap, rate limit, headers.

    Runs before routing so an oversized or rate-limited request is
    rejected before FastAPI parses anything. POST/PUT/PATCH bodies
    are buffered up to the cap (default ~11 MB) and replayed.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "GET")
        path = scope.get("path", "")
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}

        async def respond(status, payload, extra=()):
            body = json.dumps(payload).encode()
            await send({
                "type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length",
                             str(len(body)).encode())]
                + list(extra) + self._security_headers(path)})
            await send({"type": "http.response.body", "body": body})

        if service.config.public_demo and path in _DOCS_PATHS:
            await respond(404, {"detail": "not found"})
            return

        bucket = _bucket_for(method, path)
        if bucket and service.config.rate_limit_enabled:
            retry = rate_limiter.take(_client_ip(scope, headers),
                                      bucket)
            if retry:
                await respond(
                    429,
                    {"detail": {
                        "code": "rate_limited",
                        "message": "too many requests; retry after "
                                   f"{retry}s"}},
                    extra=[(b"retry-after", str(retry).encode())])
                return

        if method in ("POST", "PUT", "PATCH"):
            limit = service.config.max_request_body_bytes
            declared = headers.get("content-length", "")
            if declared.isdigit() and int(declared) > limit:
                await respond(413, {"detail": {
                    "code": "request_too_large",
                    "message": f"request body exceeds {limit} bytes"}})
                return
            body = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                if message["type"] != "http.request":
                    continue
                body.extend(message.get("body", b""))
                if len(body) > limit:
                    await respond(413, {"detail": {
                        "code": "request_too_large",
                        "message": f"request body exceeds {limit} "
                                   "bytes"}})
                    return
                if not message.get("more_body"):
                    break
            replayed = False

            async def replay():
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request",
                            "body": bytes(body), "more_body": False}
                return await receive()

            receive = replay

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                existing = {k.decode("latin-1").lower()
                            for k, _v in message.get("headers", [])}
                message = dict(message)
                message["headers"] = list(message.get("headers", [])) + [
                    (k, v) for k, v in self._security_headers(path)
                    if k.decode("latin-1") not in existing]
            await send(message)

        await self.app(scope, receive, send_with_headers)

    @staticmethod
    def _security_headers(path):
        headers = [
            (b"content-security-policy", _CSP.encode()),
            (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"no-referrer"),
            (b"x-frame-options", b"DENY"),
            (b"permissions-policy",
             b"camera=(), microphone=(), geolocation=()"),
            (b"cross-origin-opener-policy", b"same-origin"),
        ]
        if path.startswith("/api/"):
            # Import responses carry a source_id; never cache API data.
            headers.append((b"cache-control", b"no-store"))
        if service.config.public_demo:
            headers.append((
                b"strict-transport-security",
                b"max-age=31536000; includeSubDomains"))
        return headers


app.add_middleware(SecurityMiddleware)


def require_api_key(x_api_key: str = Header(default="")):
    expected = service.config.app_api_key
    if expected and not hmac.compare_digest(
            (x_api_key or "").encode("utf-8"),
            expected.encode("utf-8")):
        raise HTTPException(401, "missing or invalid X-API-Key header")


def _raise_import_failure(exc):
    raise HTTPException(exc.status, exc.detail()) from None


def _resolve_source_id(header_value, *compat_values):
    """X-Source-Id header is preferred; JSON/query values are backward
    compatibility. Any disagreement between presented ids is a 400,
    never a guess about which workspace the caller meant."""
    presented = {v.strip() for v in (header_value, *compat_values)
                 if v and v.strip()}
    if len(presented) > 1:
        raise HTTPException(400, {
            "code": "source_id_mismatch",
            "message": "conflicting source_id values presented"})
    return presented.pop() if presented else None


class IndexRequest(BaseModel):
    path: str = Field(default="sample_repo", min_length=1, max_length=500)


class GitHubImportRequest(BaseModel):
    url: str = Field(min_length=1, max_length=1000)


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=5, ge=1, le=20)
    source_id: str | None = Field(
        default=None, max_length=128, pattern=_SOURCE_ID_PATTERN)


class ReviewRequest(BaseModel):
    diff: str = Field(min_length=1, max_length=200_000)
    # Accepted for backward compatibility, ignored: review is
    # independent of any workspace.
    source_id: str | None = Field(
        default=None, max_length=128, pattern=_SOURCE_ID_PATTERN)


class EvaluateRequest(BaseModel):
    source_id: str | None = Field(
        default=None, max_length=128, pattern=_SOURCE_ID_PATTERN)


_SourceHeader = Header(default=None, alias="X-Source-Id",
                       max_length=128, pattern=_SOURCE_ID_PATTERN)


@app.get("/api/health")
def health():
    # No source/source_id/label/path/counts: nothing about live work.
    return {"status": "ok", **service.stats()}


@app.post("/api/index", dependencies=[Depends(require_api_key)])
def index(req: IndexRequest):
    try:
        return service.index(req.path)
    except ImportFailure as exc:
        _raise_import_failure(exc)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.post("/api/import/github", dependencies=[Depends(require_api_key)])
def import_github(req: GitHubImportRequest):
    try:
        return service.import_github(req.url)
    except ImportFailure as exc:
        _raise_import_failure(exc)


@app.post("/api/import/zip", dependencies=[Depends(require_api_key)])
async def import_zip(file: UploadFile = File(...)):
    limit = service.config.import_max_archive_bytes
    if file.size is not None and file.size > limit:
        raise HTTPException(413, {
            "code": "archive_too_large",
            "message": f"archive exceeds {limit} bytes"})
    data = bytearray()
    while True:
        chunk = await file.read(64 * 1024)
        if not chunk:
            break
        data.extend(chunk)
        if len(data) > limit:
            raise HTTPException(413, {
                "code": "archive_too_large",
                "message": f"archive exceeds {limit} bytes"})
    try:
        return await run_in_threadpool(
            service.import_zip, bytes(data), file.filename or "upload.zip")
    except ImportFailure as exc:
        _raise_import_failure(exc)


@app.post("/api/import/sample", dependencies=[Depends(require_api_key)])
def import_sample():
    try:
        return service.import_sample()
    except ImportFailure as exc:
        _raise_import_failure(exc)


@app.post("/api/ask", dependencies=[Depends(require_api_key)])
def ask(req: AskRequest, x_source_id: str | None = _SourceHeader):
    try:
        return service.ask(
            req.question, top_k=req.top_k,
            source_id=_resolve_source_id(x_source_id, req.source_id))
    except ImportFailure as exc:
        _raise_import_failure(exc)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.post("/api/review", dependencies=[Depends(require_api_key)])
def review(req: ReviewRequest):
    if service.config.public_demo and len(req.diff) > 20_000:
        raise HTTPException(
            413, "public demo review diffs are capped at 20000 characters")
    try:
        return service.review(req.diff)
    except ImportFailure as exc:
        _raise_import_failure(exc)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.get("/api/workspace", dependencies=[Depends(require_api_key)])
def workspace(source_id: str | None = Query(
        default=None, max_length=128, pattern=_SOURCE_ID_PATTERN),
        x_source_id: str | None = _SourceHeader):
    try:
        return service.workspace(
            source_id=_resolve_source_id(x_source_id, source_id))
    except ImportFailure as exc:
        _raise_import_failure(exc)


@app.get("/api/file", dependencies=[Depends(require_api_key)])
def read_file(path: str, source_id: str | None = Query(
        default=None, max_length=128, pattern=_SOURCE_ID_PATTERN),
        x_source_id: str | None = _SourceHeader):
    try:
        return service.read_file(
            path, source_id=_resolve_source_id(x_source_id, source_id))
    except ImportFailure as exc:
        _raise_import_failure(exc)
    except (ValueError, OSError, UnicodeDecodeError):
        raise HTTPException(400, "file is not available in the index") \
            from None


@app.post("/api/evaluate", dependencies=[Depends(require_api_key)])
def evaluate(payload: EvaluateRequest | None = Body(default=None),
             source_id: str | None = Query(
                 default=None, max_length=128,
                 pattern=_SOURCE_ID_PATTERN),
             x_source_id: str | None = _SourceHeader):
    body_source_id = payload.source_id if payload else None
    try:
        return service.evaluate(source_id=_resolve_source_id(
            x_source_id, body_source_id, source_id))
    except ImportFailure as exc:
        _raise_import_failure(exc)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.get("/")
def home():
    return FileResponse(os.path.join(FRONTEND, "index.html"))


if os.path.isdir(FRONTEND):
    app.mount("/static", StaticFiles(directory=FRONTEND), name="static")
