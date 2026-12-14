"""FastAPI entrypoint. Run: uvicorn app.main:app --port 8000
Serves the static frontend at / and the JSON API under /api.

Public demo: with PUBLIC_DEMO=1 (hosted demo), indexing is restricted to
the bundled sample_repo, the sample auto-indexes when an ask arrives on an
instance with an empty index, and review diffs are capped at 20,000 chars.

Auth: when APP_API_KEY is set, /api/index, /api/ask and /api/review require
a matching ``X-API-Key`` header. /api/health stays public. Without
APP_API_KEY the API is unauthenticated, local use only; anyone who can
reach it could index code under INDEX_ROOT, read answers about it, and
spend LLM quota. There is deliberately no CORS middleware: the frontends
are same-origin (static) or proxied (Vite dev server).
"""
import hmac
import os

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .service import CodebaseService

app = FastAPI(title="Codebase AI", version="2.0.0")
service = CodebaseService()
FRONTEND = os.path.join(os.path.dirname(__file__), "..", "frontend")


def require_api_key(x_api_key: str = Header(default="")):
    expected = service.config.app_api_key
    if expected and not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(401, "missing or invalid X-API-Key header")


class IndexRequest(BaseModel):
    path: str = Field(default="sample_repo", min_length=1, max_length=500)


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=5, ge=1, le=20)


class ReviewRequest(BaseModel):
    diff: str = Field(min_length=1, max_length=200_000)


@app.get("/api/health")
def health():
    return {"status": "ok", **service.stats()}


@app.post("/api/index", dependencies=[Depends(require_api_key)])
def index(req: IndexRequest):
    if service.config.public_demo and req.path.strip().strip("/") not in (
            "sample_repo", "./sample_repo"):
        raise HTTPException(
            403, "public demo indexes the bundled sample_repo only")
    try:
        return service.index(req.path)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.post("/api/ask", dependencies=[Depends(require_api_key)])
def ask(req: AskRequest):
    if service.config.public_demo:
        service.ensure_sample_indexed()
    try:
        return service.ask(req.question, top_k=req.top_k)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.post("/api/review", dependencies=[Depends(require_api_key)])
def review(req: ReviewRequest):
    if service.config.public_demo and len(req.diff) > 20_000:
        raise HTTPException(
            413, "public demo review diffs are capped at 20000 characters")
    try:
        return service.review(req.diff)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.get("/api/workspace", dependencies=[Depends(require_api_key)])
def workspace():
    if service.config.public_demo:
        service.ensure_sample_indexed()
    return service.workspace()


@app.get("/api/file", dependencies=[Depends(require_api_key)])
def read_file(path: str):
    if service.config.public_demo:
        service.ensure_sample_indexed()
    try:
        return service.read_file(path)
    except (ValueError, OSError, UnicodeDecodeError):
        raise HTTPException(400, "file is not available in the index") from None


@app.post("/api/evaluate", dependencies=[Depends(require_api_key)])
def evaluate():
    if service.config.public_demo:
        service.ensure_sample_indexed()
    try:
        return service.evaluate()
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.get("/")
def home():
    return FileResponse(os.path.join(FRONTEND, "index.html"))


if os.path.isdir(FRONTEND):
    app.mount("/static", StaticFiles(directory=FRONTEND), name="static")
