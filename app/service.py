"""Orchestrator: wires Indexer -> Store -> Retriever/Answer/Checker and
Reviewer, with measured timings on every operation.

Indexing boundary: the requested path is resolved with realpath (so ``..``
and symlinks cannot escape) and must lie inside INDEX_ROOT. Relative paths
are resolved against INDEX_ROOT, not the process working directory.
Responses report paths relative to INDEX_ROOT, never absolute server paths.
"""
import hashlib
import logging
import os
import threading
import time

from .agents import AnswerAgent, Indexer, Reviewer
from .config import Config
from .evaluator import evaluate
from .harness import Harness, Tools
from .llm import LLMClient
from .store import make_cache, make_store

log = logging.getLogger(__name__)


class CodebaseService:
    def __init__(self, config=None, store=None, cache=None, llm=None):
        self.config = config or Config.from_env()
        self.store = store or make_store(self.config.database_url)
        self.cache = cache or make_cache(self.config.redis_url)
        self.indexer = Indexer(self.config.max_file_bytes,
                               self.config.max_index_files)
        self.llm = llm or LLMClient(self.config)
        self.answer_agent = AnswerAgent(self.llm)
        self.reviewer = Reviewer()
        self.harness = Harness(self.llm, reviewer=self.reviewer)
        self._eval_cache = None
        self.indexed_path = None  # relative to INDEX_ROOT
        self._generation = 0  # bumped on every index; part of cache keys
        self._lock = threading.RLock()

    def _resolve_index_path(self, path):
        allowed = os.path.realpath(self.config.index_root)
        candidate = path if os.path.isabs(path) else os.path.join(allowed, path)
        root = os.path.realpath(candidate)
        if os.path.commonpath([root, allowed]) != allowed:
            raise ValueError("path outside INDEX_ROOT")
        return root, allowed

    def index(self, path):
        root, allowed = self._resolve_index_path(path)
        with self._lock:
            t0 = time.perf_counter()
            chunks, files = self.indexer.scan(root)
            self.store.replace_all(chunks)
            self.indexed_path = os.path.relpath(root, allowed)
            self._generation += 1
            self._eval_cache = None
            # Answers cached against the previous index are now stale.
            try:
                self.cache.clear()
            except Exception:
                log.exception("cache clear after index failed")
            return {"path": self.indexed_path, "files_scanned": files,
                    "chunks": len(chunks),
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2)}

    def ask(self, question, top_k=5):
        question = (question or "").strip()
        if not question:
            raise ValueError("question must not be empty")
        with self._lock:
            generation = self._generation
            chunks = self.store.all_chunks()
        key = "ask:" + hashlib.sha256(
            f"{generation}|{self.config.llm_provider}|"
            f"{self.config.llm_model}|{question}|{top_k}".encode()
        ).hexdigest()
        try:
            cached = self.cache.get(key)
        except Exception:
            log.exception("cache get failed; answering without cache")
            cached = None
        if cached:
            cached["cached"] = True
            return cached
        t0 = time.perf_counter()
        result = self.harness.ask(question, chunks, top_k=top_k)
        result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        result["cached"] = False
        try:
            self.cache.set(key, result)
        except Exception:
            log.exception("cache set failed")
        return result

    def workspace(self):
        """File tree for the UI, built from the index only."""
        with self._lock:
            chunks = self.store.all_chunks()
        return {
            "indexed_path": self.indexed_path,
            "files": Tools(chunks).list_files(),
            "chunks": len(chunks),
            "public_demo": bool(self.config.public_demo),
        }

    def read_file(self, path):
        """Read one indexed file for the code viewer.

        The path must name a file present in the index, resolve inside
        the indexed root, and pass the same size cap as indexing.
        """
        path = (path or "").strip()
        with self._lock:
            chunks = self.store.all_chunks()
            indexed = self.indexed_path
        known = {c.file for c in chunks}
        if path not in known:
            raise ValueError("file is not in the index")
        root, _allowed = self._resolve_index_path(indexed or "sample_repo")
        real = os.path.realpath(os.path.join(root, path))
        if os.path.commonpath([real, root]) != root:
            raise ValueError("path outside indexed repo")
        if os.path.islink(os.path.join(root, path)):
            raise ValueError("symlinked files are not served")
        if os.path.getsize(real) > self.config.max_file_bytes:
            raise ValueError("file too large to serve")
        with open(real, encoding="utf-8", errors="strict") as fh:
            lines = fh.read().splitlines()
        symbols = [c.symbol for c in chunks
                   if c.file == path and c.symbol not in ("", "<module>")]
        return {"file": path, "lines": lines,
                "line_count": len(lines), "symbols": symbols}

    def evaluate(self):
        """Run the golden set. Cached per index generation."""
        with self._lock:
            if self._eval_cache is not None:
                cached = dict(self._eval_cache)
                cached["cached"] = True
                return cached
            chunks = self.store.all_chunks()
        if not chunks:
            raise ValueError("index a repo before running the evaluator")
        t0 = time.perf_counter()
        result = evaluate(self.harness, chunks)
        result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        result["cached"] = False
        with self._lock:
            self._eval_cache = result
        return result

    def review(self, diff):
        if not (diff or "").strip():
            raise ValueError("diff must not be empty")
        t0 = time.perf_counter()
        result = self.reviewer.review(diff).to_dict()
        result["trace"] = [
            {"step": 1, "actor": "Planner", "action": "plan",
             "detail": "review_diff", "ms": 0.0},
            {"step": 2, "actor": "Tool", "action": "review_diff",
             "detail": f"{len(result['findings'])} findings",
             "ms": round((time.perf_counter() - t0) * 1000, 2)},
        ]
        result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        return result

    def ensure_sample_indexed(self):
        """Index the bundled sample repo if nothing is indexed yet.

        Used by public-demo mode: on serverless hosting each instance has
        its own in-memory store, so an ask may land on an instance that
        never saw the index request.
        """
        if self.store.stats()["chunks"] == 0:
            self.index("sample_repo")

    def stats(self):
        return {**self.store.stats(),
                "indexed_path": self.indexed_path,
                "llm_provider": self.config.llm_provider,
                "store": getattr(self.store, "kind", "unknown"),
                "cache": getattr(self.cache, "kind", "unknown"),
                "auth_required": bool(self.config.app_api_key),
                "public_demo": bool(self.config.public_demo)}
