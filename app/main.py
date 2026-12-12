"""FastAPI entrypoint. Run: uvicorn app.main:app --reload --port 8000
Serves the static frontend at / and the JSON API under /api.
"""
import os

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .service import CodebaseService

app = FastAPI(title="Codebase AI", version="0.1.0")
service = CodebaseService()
FRONTEND = os.path.join(os.path.dirname(__file__), "..", "frontend")


class IndexRequest(BaseModel):
    path: str = Field(default="sample_repo")


class AskRequest(BaseModel):
    question: str
    top_k: int = Field(default=5, ge=1, le=20)


class ReviewRequest(BaseModel):
    diff: str


@app.get("/api/health")
def health():
    return {"status": "ok", **service.stats()}


@app.post("/api/index")
def index(req: IndexRequest):
    try:
        return service.index(req.path)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/ask")
def ask(req: AskRequest):
    return service.ask(req.question, top_k=req.top_k)


@app.post("/api/review")
def review(req: ReviewRequest):
    return service.review(req.diff)


@app.get("/")
def home():
    return FileResponse(os.path.join(FRONTEND, "index.html"))


if os.path.isdir(FRONTEND):
    app.mount("/static", StaticFiles(directory=FRONTEND), name="static")
