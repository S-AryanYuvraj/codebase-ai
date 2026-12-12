"""Indexer agent: scan a repo, chunk code by function/class where possible,
fall back to fixed-size windows, keep exact 1-based line ranges for citations.

Safety boundary: symlinks are never followed. A symlinked directory or file
inside the indexed root that points outside it is skipped, hidden
directories and ``.env*`` files are skipped, and every file read must
resolve (realpath) to a location inside the indexed root.
"""
import os
import re

from ..models import Chunk

EXTENSIONS = {".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".go", ".rb",
              ".md", ".txt", ".sql", ".html", ".css"}
SKIP_DIRS = {".git", "node_modules", "__pycache__", "venv", ".venv", "dist",
             "build", "target", ".next"}
# Top-level-ish definitions across the supported languages.
DEF_RE = re.compile(
    r"^\s*(?:async\s+def|def|class|function|func|public\s+[\w<>\[\]]+\s+\w+|"
    r"const\s+\w+\s*=\s*(?:async\s*)?\()\s*([A-Za-z_][\w]*)?")
DECORATOR_RE = re.compile(r"^\s*@[\w.]+")
MAX_CHUNK_LINES = 60


def _inside(path, root):
    return os.path.commonpath([path, root]) == root


class Indexer:
    def __init__(self, max_file_bytes=262144, max_files=5000):
        self.max_file_bytes = max_file_bytes
        self.max_files = max_files

    def scan(self, root):
        """Return (chunks, files_scanned). Paths are relative to root."""
        root = os.path.realpath(root)
        if not os.path.isdir(root):
            raise ValueError("not a directory under INDEX_ROOT")
        chunks, files = [], 0
        for dirpath, dirnames, filenames in os.walk(root):
            # Never descend into symlinked, hidden, or dependency dirs.
            dirnames[:] = [
                d for d in dirnames
                if d not in SKIP_DIRS and not d.startswith(".")
                and not os.path.islink(os.path.join(dirpath, d))]
            for name in sorted(filenames):
                if name.startswith(".env"):
                    continue
                if os.path.splitext(name)[1].lower() not in EXTENSIONS:
                    continue
                path = os.path.join(dirpath, name)
                if os.path.islink(path):
                    continue
                real = os.path.realpath(path)
                if not _inside(real, root):
                    continue
                try:
                    if os.path.getsize(real) > self.max_file_bytes:
                        continue
                    with open(real, encoding="utf-8", errors="strict") as fh:
                        lines = fh.read().splitlines()
                except (OSError, UnicodeDecodeError):
                    continue
                files += 1
                if files > self.max_files:
                    raise ValueError(
                        f"more than MAX_INDEX_FILES ({self.max_files}) "
                        "indexable files; index a smaller directory")
                rel = os.path.relpath(real, root)
                chunks.extend(self.chunk_file(rel, lines))
        return chunks, files

    def chunk_file(self, rel_path, lines):
        starts = []
        for i, ln in enumerate(lines):
            if DEF_RE.match(ln):
                start = i
                # Keep decorators with the definition they annotate.
                while start > 0 and DECORATOR_RE.match(lines[start - 1]):
                    start -= 1
                if not starts or starts[-1] != start:
                    starts.append(start)
        if not starts:
            return self._windows(rel_path, lines, 0, len(lines), "")
        chunks = []
        if starts[0] > 0:  # imports / module header before first definition
            chunks += self._windows(rel_path, lines, 0, starts[0], "<module>")
        for idx, start in enumerate(starts):
            end = starts[idx + 1] if idx + 1 < len(starts) else len(lines)
            # Symbol comes from the def/class line, after any decorators.
            symbol = ""
            for j in range(start, end):
                m = DEF_RE.match(lines[j])
                if m:
                    symbol = (m.group(1) or "").strip()
                    break
            chunks += self._windows(rel_path, lines, start, end, symbol)
        return [c for c in chunks if c.text.strip()]

    def _windows(self, rel_path, lines, start, end, symbol):
        out = []
        for s in range(start, end, MAX_CHUNK_LINES):
            e = min(s + MAX_CHUNK_LINES, end)
            # Trim blank lines so the cited range matches the chunk text.
            while s < e and not lines[s].strip():
                s += 1
            while e > s and not lines[e - 1].strip():
                e -= 1
            if s >= e:
                continue
            text = "\n".join(lines[s:e]).rstrip()
            if text.strip():
                out.append(Chunk(file=rel_path, start_line=s + 1, end_line=e,
                                 text=text, symbol=symbol))
        return out
