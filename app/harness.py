"""Agent harness: planner, safe tools, executor loop, citation retry.

The model alone cannot do work. This module is the part around it.

Planner picks tools from the question. Tools only read the index, never
the shell and never paths outside the indexed repo. Executor runs the
plan, the Checker verifies citations, and a failed check sends the
Answer step back with wider retrieval, at most twice. Every step lands
in a trace the UI can show, so a reader can see what ran and in what
order instead of trusting a black box.

Guardrails: a hard cap on steps and retries, questions capped by the
API layer, public demo locked to the bundled sample repo by the API
layer, and answers labelled with the provider that actually answered.
"""
import re
import time

from .agents.checker import Checker
from .agents.retriever import Retriever
from .llm import mock_answer
from .models import Answer

MAX_STEPS = 8
MAX_RETRIES = 2

REVIEW_WORDS = ("review", "diff", "pull request", "pr review")
LOCATE_WORDS = ("where", "which file", "located", "defined")
TEST_WORDS = ("test", "tests", "check the index", "run checks")


class Planner:
    """Rule based planner. Small and readable on purpose.

    A model planner can swap in later behind the same plan shape:
    a list of tool names plus the reason each one was picked.
    """

    def plan(self, question):
        q = (question or "").lower()
        steps = []
        if any(w in q for w in REVIEW_WORDS) and ("diff" in q or "+++" in q):
            steps.append(("review_diff", "question asks for a diff review"))
            return steps
        if any(w in q for w in LOCATE_WORDS):
            steps.append(("list_files", "locate question, show the file map"))
        steps.append(("search_code", "find chunks that match the question"))
        steps.append(("read_chunk", "read the best matching chunk in full"))
        steps.append(("answer", "draft an answer with citations"))
        steps.append(("verify_citations", "checker verifies every citation"))
        if any(w in q for w in TEST_WORDS):
            steps.append(("run_checks", "question asks about checks"))
        return steps[:MAX_STEPS]


class Tools:
    """Safe tools over the index. No shell, no arbitrary file reads."""

    def __init__(self, chunks, reviewer=None):
        self.chunks = list(chunks)
        self.reviewer = reviewer

    def list_files(self):
        files = {}
        for chunk in self.chunks:
            entry = files.setdefault(
                chunk.file, {"file": chunk.file, "chunks": 0,
                             "symbols": [], "last_line": 0})
            entry["chunks"] += 1
            entry["last_line"] = max(entry["last_line"], chunk.end_line)
            if chunk.symbol and chunk.symbol not in ("<module>",):
                entry["symbols"].append(chunk.symbol)
        return [files[name] for name in sorted(files)]

    def search_code(self, question, top_k=5):
        return Retriever(self.chunks).search(question, top_k=top_k)

    def read_chunk(self, citation):
        match = re.match(r"(.+):(\d+)-(\d+)$", citation or "")
        if not match:
            return None
        file, start, end = match.group(1), int(match.group(2)), int(
            match.group(3))
        for chunk in self.chunks:
            if (chunk.file == file and chunk.start_line <= start
                    and end <= chunk.end_line):
                return chunk
        return None

    def review_diff(self, diff):
        if self.reviewer is None:
            raise ValueError("reviewer tool is not wired")
        return self.reviewer.review(diff)

    def run_checks(self):
        """Sample only checks. No user code is executed."""
        files = self.list_files()
        return {
            "files": len(files),
            "chunks": len(self.chunks),
            "symbols": sum(len(f["symbols"]) for f in files),
            "note": "index checks only, no code was executed",
        }


class Harness:
    """Executor loop around planner, tools, answer and checker."""

    def __init__(self, llm, reviewer=None):
        self.llm = llm
        self.reviewer = reviewer
        self.planner = Planner()

    def ask(self, question, chunks, top_k=5):
        trace = []
        tools = Tools(chunks, reviewer=self.reviewer)

        def step(actor, action, detail, started):
            trace.append({
                "step": len(trace) + 1,
                "actor": actor,
                "action": action,
                "detail": detail,
                "ms": round((time.perf_counter() - started) * 1000, 2),
            })

        t0 = time.perf_counter()
        plan = self.planner.plan(question)
        step("Planner", "plan",
             " -> ".join(name for name, _why in plan), t0)

        planned = [name for name, _why in plan]
        if "list_files" in planned:
            t0 = time.perf_counter()
            files = tools.list_files()
            step("Tool", "list_files", f"{len(files)} files in index", t0)

        attempts = 0
        answer = None
        scored = []
        while attempts <= MAX_RETRIES:
            attempts += 1
            widen = 1 if attempts == 1 else 2
            t0 = time.perf_counter()
            scored = tools.search_code(
                question, top_k=min(top_k * widen, 20))
            step("Tool", "search_code",
                 f"attempt {attempts}, {len(scored)} chunks matched", t0)
            if scored:
                t0 = time.perf_counter()
                top = tools.read_chunk(scored[0].chunk.citation)
                step("Tool", "read_chunk",
                     top.citation if top else "top chunk unreadable", t0)
            t0 = time.perf_counter()
            text, provider = self.llm.answer(question, scored)
            step("Answer", "draft", f"provider {provider}", t0)
            t0 = time.perf_counter()
            citations, checks = Checker(chunks).verify(text)
            ok = bool(citations) and all(c.ok for c in checks)
            step("Checker", "verify_citations",
                 "all citations verified" if ok
                 else "citation check failed", t0)
            answer = Answer(question=question, text=text,
                            citations=citations, checks=checks,
                            provider=provider, retrieved=len(scored))
            if ok or not scored:
                break
            if attempts <= MAX_RETRIES:
                t0 = time.perf_counter()
                step("Harness", "retry",
                     "widening retrieval and drafting again", t0)
        if answer is not None and not answer.verified and scored:
            # Last resort after retries: extractive text whose citations
            # come straight from retrieved chunks. Labelled, never
            # passed off as a model answer.
            t0 = time.perf_counter()
            text = mock_answer(question, scored)
            citations, checks = Checker(chunks).verify(text)
            step("Harness", "fallback",
                 "extractive answer after failed citation checks", t0)
            answer = Answer(
                question=question, text=text, citations=citations,
                checks=checks,
                provider="mock (citation retry failed)",
                retrieved=len(scored))
        if "run_checks" in planned:
            t0 = time.perf_counter()
            checks = tools.run_checks()
            step("Tool", "run_checks",
                 f"{checks['files']} files, {checks['chunks']} chunks, "
                 "no code executed", t0)
        result = answer.to_dict()
        result["trace"] = trace
        result["plan"] = [name for name, _why in plan]
        result["attempts"] = attempts
        result["tools_used"] = sorted(
            {entry["action"] for entry in trace
             if entry["actor"] == "Tool"})
        return result
