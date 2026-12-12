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
        self.answer_agent = AnswerAgent(llm or LLMClient(self.config))
        self.reviewer = Reviewer()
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
        answer = self.answer_agent.answer(question, chunks, top_k=top_k)
        result = answer.to_dict()
        result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        result["cached"] = False
        try:
            self.cache.set(key, result)
        except Exception:
            log.exception("cache set failed")
        return result

    def review(self, diff):
        if not (diff or "").strip():
            raise ValueError("diff must not be empty")
        t0 = time.perf_counter()
        result = self.reviewer.review(diff).to_dict()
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
