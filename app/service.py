"""Orchestrator: wires Indexer -> Store -> Retriever/Answer/Checker and
Reviewer, with measured timings on every operation (no invented numbers).
"""
import hashlib
import os
import time

from .agents import AnswerAgent, Indexer, Reviewer
from .config import Config
from .llm import LLMClient
from .store import make_cache, make_store


class CodebaseService:
    def __init__(self, config=None, store=None, cache=None, llm=None):
        self.config = config or Config.from_env()
        self.store = store or make_store(self.config.database_url)
        self.cache = cache or make_cache(self.config.redis_url)
        self.indexer = Indexer(self.config.max_file_bytes)
        self.answer_agent = AnswerAgent(llm or LLMClient(self.config))
        self.reviewer = Reviewer()
        self.indexed_root = None

    def index(self, path):
        root = os.path.abspath(path)
        allowed = os.path.abspath(self.config.index_root)
        if os.path.commonpath([root, allowed]) != allowed:
            raise ValueError(f"path outside INDEX_ROOT ({allowed})")
        t0 = time.perf_counter()
        chunks, files = self.indexer.scan(root)
        self.store.replace_all(chunks)
        self.indexed_root = root
        return {"root": root, "files_scanned": files,
                "chunks": len(chunks),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2)}

    def ask(self, question, top_k=5):
        chunks = self.store.all_chunks()
        key = "ask:" + hashlib.sha256(
            f"{self.indexed_root}|{question}|{top_k}".encode()).hexdigest()
        cached = self.cache.get(key)
        if cached:
            cached["cached"] = True
            return cached
        t0 = time.perf_counter()
        answer = self.answer_agent.answer(question, chunks, top_k=top_k)
        result = answer.to_dict()
        result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        result["cached"] = False
        self.cache.set(key, result)
        return result

    def review(self, diff):
        t0 = time.perf_counter()
        result = self.reviewer.review(diff).to_dict()
        result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        return result

    def stats(self):
        return {**self.store.stats(), "indexed_root": self.indexed_root,
                "llm_provider": self.config.llm_provider}
