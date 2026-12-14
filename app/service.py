"""Orchestrator: wires Indexer -> Retriever/Answer/Checker and Reviewer,
with measured timings on every operation.

Workspaces are per-session: every import/index call (GitHub, ZIP,
sample, local path) creates a brand-new workspace with a unique,
unguessable ``source_id`` and stores it in a thread-safe registry
``dict[source_id, Workspace]`` bounded by an idle TTL (default 30
minutes) and an LRU cap (default 20). The sample gets a fresh
``source_id`` like everything else; only its ``source.type`` is
``"sample"``. Importing never replaces or clobbers another session's
workspace, and nothing is auto-indexed at boot or on a bare request.

The import response is the only place the creator receives the
``source_id``. Ask/workspace/file/evaluate require it (the API layer
takes it from the ``X-Source-Id`` header, with JSON/query kept for
backward compatibility) and never echo it back; an absent, unknown or
expired id is 409 ``workspace_expired`` - never another workspace and
never a silent sample substitution. Review is independent of any
workspace: it needs no source and echoes none. Health reports no
source, label, path or counts that could identify a live workspace.
The golden evaluator runs only on a sample-type workspace owned by
the presented ``source_id``.

Imported file contents are held in memory only (never on disk), already
secret-filtered by the indexer/importer, and the file viewer serves
only from that in-memory copy. Answer/evaluator caches are keyed by
``source_id`` + workspace generation, so sessions cannot read each
other's cached results. Extraction and evaluation run under bounded
concurrency semaphores so a burst cannot pin every worker thread.

Indexing boundary: local paths are resolved with realpath (so ``..``
and symlinks cannot escape) and must lie inside INDEX_ROOT. Relative
paths resolve against INDEX_ROOT, not the process working directory.
Responses report paths relative to INDEX_ROOT, never absolute paths.
Local indexing obeys the same ImportLimits caps (files, total text,
entries) as ZIP/GitHub imports. In public-demo mode local indexing is
restricted to the bundled sample_repo and storage/cache are forced
in-memory regardless of DATABASE_URL/REDIS_URL (fail closed hosted).
"""
import hashlib
import logging
import os
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field

from .agents import AnswerAgent, Indexer, Reviewer
from .agents.indexer import strip_format_chars
from .config import Config
from .evaluator import evaluate
from .harness import Harness, Tools
from .importer import (GitHubTarget, ImportFailure, ImportLimits,
                       WorkspaceExpired, extract_zip,
                       fetch_github_archive, parse_github_url,
                       sanitize_zip_label)
from .llm import LLMClient
from .store import InMemoryStore, MemoryCache, make_cache, make_store

log = logging.getLogger(__name__)

SAMPLE_SOURCE = {"type": "sample", "label": "sample_repo",
                 "url": None, "ref": None}


def _skipped_with_total(skipped):
    out = dict(skipped)
    out["total"] = sum(skipped.values())
    return out


@dataclass
class Workspace:
    """One session's indexed repo. Immutable after install except for
    LRU/TTL bookkeeping and its private evaluator cache."""

    source_id: str
    source: dict
    indexed_path: str
    chunks: list
    contents: dict  # {rel_path: secret-filtered text}
    skipped: dict
    generation: int
    created_at: float = field(default_factory=time.monotonic)
    last_access: float = field(default_factory=time.monotonic)
    eval_cache: dict | None = None


class CodebaseService:
    def __init__(self, config=None, store=None, cache=None, llm=None,
                 github_fetcher=None):
        self.config = config or Config.from_env()
        if self.config.public_demo:
            # Fail closed hosted: never touch a configured database or
            # Redis from the public demo, whatever the env says.
            self.store = store or InMemoryStore()
            self.cache = cache or MemoryCache()
        else:
            self.store = store or make_store(self.config.database_url)
            self.cache = cache or make_cache(self.config.redis_url)
        limits = ImportLimits.from_config(self.config)
        self.indexer = Indexer(
            self.config.max_file_bytes,
            max_files=limits.max_files,
            max_total_text_bytes=limits.max_total_text_bytes,
            max_entries=limits.max_entries)
        self.llm = llm or LLMClient(self.config)
        self.answer_agent = AnswerAgent(self.llm)
        self.reviewer = Reviewer()
        self.harness = Harness(self.llm, reviewer=self.reviewer)
        # Injectable for tests; signature (owner, repo, ref, limits)
        # -> (archive_bytes, resolved_ref).
        self.github_fetcher = github_fetcher or fetch_github_archive
        self._workspaces: OrderedDict[str, Workspace] = OrderedDict()
        self._generation = 0
        self._lock = threading.RLock()
        # Bounded concurrency: extraction (scan/unzip/chunk) and the
        # evaluator are the expensive paths. Excess callers wait
        # briefly, then get a clear 429 instead of queueing unbounded.
        self._extract_sem = threading.BoundedSemaphore(2)
        self._eval_sem = threading.BoundedSemaphore(1)

    @property
    def limits(self):
        return ImportLimits.from_config(self.config)

    @contextmanager
    def _guarded(self, semaphore, what, timeout=10):
        if not semaphore.acquire(timeout=timeout):
            raise ImportFailure(
                429, "server_busy",
                f"too many concurrent {what} requests; retry shortly")
        try:
            yield
        finally:
            semaphore.release()

    # -- workspace registry ---------------------------------------------

    def _prune_locked(self, now=None):
        """Drop idle-expired workspaces, then enforce the LRU cap.
        Caller must hold ``self._lock``."""
        now = time.monotonic() if now is None else now
        ttl = self.config.workspace_ttl_seconds
        expired = [sid for sid, ws in self._workspaces.items()
                   if now - ws.last_access > ttl]
        for sid in expired:
            del self._workspaces[sid]
        cap = max(1, self.config.workspace_max_count)
        while len(self._workspaces) > cap:
            self._workspaces.popitem(last=False)  # least recently used

    def _install(self, chunks, contents, source, indexed_path, skipped):
        """Register a new workspace; returns its unique source_id.
        Existing workspaces are untouched (subject to TTL/LRU)."""
        with self._lock:
            self._generation += 1
            source_id = uuid.uuid4().hex
            self._workspaces[source_id] = Workspace(
                source_id=source_id, source=dict(source),
                indexed_path=indexed_path, chunks=list(chunks),
                contents=dict(contents), skipped=dict(skipped),
                generation=self._generation)
            self._prune_locked()
            return source_id

    def _get_workspace(self, source_id):
        """Resolve the caller's own workspace or raise 409.

        Absent, unknown and expired ids are indistinguishable by
        design, and no other workspace is ever substituted.
        """
        source_id = (source_id or "").strip()
        if not source_id:
            raise WorkspaceExpired(
                "no source_id presented; import a source first and "
                "send its source_id in the X-Source-Id header")
        with self._lock:
            self._prune_locked()
            workspace = self._workspaces.get(source_id)
            if workspace is None:
                raise WorkspaceExpired()
            workspace.last_access = time.monotonic()
            self._workspaces.move_to_end(source_id)
            return workspace

    def _workspace_payload(self, workspace):
        by_file = {entry["file"]: entry
                   for entry in Tools(workspace.chunks).list_files()}
        for path, text in workspace.contents.items():
            line_count = len(text.splitlines())
            entry = by_file.setdefault(
                path, {"file": path, "chunks": 0, "symbols": [],
                       "last_line": 0})
            entry["last_line"] = max(entry["last_line"], line_count)
        return {
            "indexed_path": workspace.indexed_path,
            "files": [by_file[name] for name in sorted(by_file)],
            "chunks": len(workspace.chunks),
            "public_demo": bool(self.config.public_demo),
            "source": dict(workspace.source),
            "skipped": _skipped_with_total(workspace.skipped),
        }

    def _import_response(self, workspace, path, files_scanned, started):
        payload = self._workspace_payload(workspace)
        return {
            # The one and only place a source_id is handed out.
            "source_id": workspace.source_id,
            "source": dict(workspace.source),
            "path": path,
            "files_scanned": files_scanned,
            "files": payload["files"],
            "chunks": len(workspace.chunks),
            "skipped": _skipped_with_total(workspace.skipped),
            "skipped_total": sum(workspace.skipped.values()),
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
            "workspace": payload,
        }

    def _create(self, chunks, contents, source, indexed_path, skipped,
                path, files_scanned, started):
        source_id = self._install(chunks, contents, source,
                                  indexed_path, skipped)
        workspace = self._get_workspace(source_id)
        return self._import_response(workspace, path, files_scanned,
                                     started)

    # -- creating workspaces ---------------------------------------------

    def _resolve_index_path(self, path):
        allowed = os.path.realpath(self.config.index_root)
        candidate = path if os.path.isabs(path) else os.path.join(
            allowed, path)
        root = os.path.realpath(candidate)
        if os.path.commonpath([root, allowed]) != allowed:
            raise ValueError("path outside INDEX_ROOT")
        return root, allowed

    def index(self, path):
        """Index a local directory under INDEX_ROOT, with the same
        total caps (files / total text / entries) as imports."""
        started = time.perf_counter()
        if self.config.public_demo:
            # Checked before touching the filesystem, so the public
            # demo cannot be used to probe local paths at all.
            candidate = (path or "").strip().strip("/")
            if candidate.startswith("./"):
                candidate = candidate[2:]
            if candidate != "sample_repo":
                raise ImportFailure(
                    403, "public_demo_local_index_forbidden",
                    "public demo indexes the bundled sample_repo only; "
                    "use /api/import/github or /api/import/zip for "
                    "other code")
        root, allowed = self._resolve_index_path(path)
        rel = os.path.relpath(root, allowed).replace(os.sep, "/")
        limits = self.limits
        with self._guarded(self._extract_sem, "index"):
            try:
                detailed = self.indexer.scan_detailed(
                    root, max_files=limits.max_files,
                    max_total_text_bytes=limits.max_total_text_bytes,
                    max_entries=limits.max_entries)
            except ValueError as exc:
                if "not a directory" in str(exc):
                    raise
                raise ImportFailure(413, "index_too_large",
                                    str(exc)) from None
        if rel == "sample_repo":
            source = dict(SAMPLE_SOURCE)
        else:
            label = rel if rel != "." else os.path.basename(root)
            source = {"type": "local",
                      "label": strip_format_chars(label),
                      "url": None, "ref": None}
        return self._create(
            detailed["chunks"], detailed["files"], source, rel,
            detailed["skipped"], rel, len(detailed["files"]), started)

    def import_sample(self):
        """Create a fresh sample workspace with its own source_id."""
        started = time.perf_counter()
        root, _allowed = self._resolve_index_path("sample_repo")
        limits = self.limits
        with self._guarded(self._extract_sem, "import"):
            try:
                detailed = self.indexer.scan_detailed(
                    root, max_files=limits.max_files,
                    max_total_text_bytes=limits.max_total_text_bytes,
                    max_entries=limits.max_entries)
            except ValueError as exc:
                raise ImportFailure(500, "sample_unavailable",
                                    str(exc)) from None
        return self._create(
            detailed["chunks"], detailed["files"], dict(SAMPLE_SOURCE),
            "sample_repo", detailed["skipped"], "sample_repo",
            len(detailed["files"]), started)

    def import_zip(self, data, filename):
        started = time.perf_counter()
        label = sanitize_zip_label(filename)
        with self._guarded(self._extract_sem, "import"):
            files, skipped = extract_zip(data, self.limits)
            chunks = self.indexer.chunk_memory(files)
        source = {"type": "zip", "label": label, "url": None,
                  "ref": None}
        return self._create(chunks, files, source, label, skipped,
                            label, len(files), started)

    def import_github(self, url):
        started = time.perf_counter()
        target = parse_github_url(url)
        archive, ref = self.github_fetcher(
            target.owner, target.repo, target.ref, self.limits)
        with self._guarded(self._extract_sem, "import"):
            files, skipped = extract_zip(archive, self.limits)
            chunks = self.indexer.chunk_memory(files)
        resolved = GitHubTarget(target.owner, target.repo, ref)
        source = {"type": "github", "label": resolved.label,
                  "url": resolved.url, "ref": ref}
        return self._create(chunks, files, source, resolved.label,
                            skipped, resolved.label, len(files), started)

    def ensure_sample_indexed(self, source_id=None):
        """Back-compat helper: validate ``source_id`` if given, else
        create a new sample workspace and return its import response.
        Never touches any other session's workspace."""
        if source_id:
            self._get_workspace(source_id)
            return None
        return self.import_sample()

    # -- using a workspace ------------------------------------------------

    def ask(self, question, top_k=5, source_id=None):
        question = (question or "").strip()
        if not question:
            raise ValueError("question must not be empty")
        workspace = self._get_workspace(source_id)
        key = "ask:" + hashlib.sha256(
            f"{workspace.source_id}|{workspace.generation}|"
            f"{self.config.llm_provider}|{self.config.llm_model}|"
            f"{question}|{top_k}".encode()
        ).hexdigest()
        try:
            cached = self.cache.get(key)
        except Exception:
            log.exception("cache get failed; answering without cache")
            cached = None
        if cached:
            cached["cached"] = True
            cached["source"] = dict(workspace.source)
            cached.pop("source_id", None)
            return cached
        t0 = time.perf_counter()
        result = self.harness.ask(question, workspace.chunks,
                                  top_k=top_k)
        result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        result["cached"] = False
        result["source"] = dict(workspace.source)
        result.pop("source_id", None)
        try:
            self.cache.set(key, result)
        except Exception:
            log.exception("cache set failed")
        return result

    def workspace(self, source_id=None):
        """File tree for the caller's own workspace only."""
        return self._workspace_payload(self._get_workspace(source_id))

    def read_file(self, path, source_id=None):
        """Read one indexed file from the caller's workspace.

        Serves only the in-memory, secret-filtered contents captured
        at import/index time; there is no disk fallback, so a skipped
        or redacted secret can never be served here.
        """
        workspace = self._get_workspace(source_id)
        path = strip_format_chars((path or "").strip())
        if path not in workspace.contents:
            raise ValueError("file is not in the index")
        lines = workspace.contents[path].splitlines()
        symbols = [c.symbol for c in workspace.chunks
                   if c.file == path and c.symbol not in ("", "<module>")]
        return {"file": path, "lines": lines,
                "line_count": len(lines), "symbols": symbols,
                "source": dict(workspace.source)}

    def evaluate(self, source_id=None):
        """Run the golden set on the caller's sample workspace only.

        The golden questions describe the bundled sample repo, so
        scoring any other workspace would be a fake metric: a
        non-sample workspace owned by the caller is 409
        ``evaluator_sample_only``; an absent/unknown/expired id is
        409 ``workspace_expired`` like everywhere else.
        """
        workspace = self._get_workspace(source_id)
        if workspace.source["type"] != "sample":
            raise ImportFailure(
                409, "evaluator_sample_only",
                "the golden evaluator only runs on the bundled sample "
                "repo; import the sample to run it")
        with self._lock:
            if workspace.eval_cache is not None:
                cached = dict(workspace.eval_cache)
                cached["cached"] = True
                cached["source"] = dict(workspace.source)
                cached.pop("source_id", None)
                return cached
        with self._guarded(self._eval_sem, "evaluate"):
            # Re-check inside the semaphore: a queued twin may have
            # filled the cache while we waited.
            with self._lock:
                if workspace.eval_cache is not None:
                    cached = dict(workspace.eval_cache)
                    cached["cached"] = True
                    cached["source"] = dict(workspace.source)
                    cached.pop("source_id", None)
                    return cached
            t0 = time.perf_counter()
            result = evaluate(self.harness, workspace.chunks)
            result["elapsed_ms"] = round(
                (time.perf_counter() - t0) * 1000, 2)
            result["cached"] = False
            result["source"] = dict(workspace.source)
            result.pop("source_id", None)
            with self._lock:
                workspace.eval_cache = result
            return result

    def review(self, diff, source_id=None):
        """Review a diff. Independent of any workspace: ``source_id``
        is accepted for backward compatibility and ignored, and the
        response echoes no source information."""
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

    def stats(self):
        """Health payload: no source, source_id, label, path or
        per-workspace counts - nothing that identifies live work."""
        return {
            "llm_provider": self.config.llm_provider,
            "auth_required": bool(self.config.app_api_key),
            "public_demo": bool(self.config.public_demo),
        }
