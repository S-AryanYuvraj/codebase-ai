"""Indexer agent: scan a repo, chunk code by function/class where possible,
fall back to fixed-size windows, keep exact 1-based line ranges for citations.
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
MAX_CHUNK_LINES = 60


class Indexer:
    def __init__(self, max_file_bytes=262144):
        self.max_file_bytes = max_file_bytes

    def scan(self, root):
        """Return (chunks, files_scanned). Paths are relative to root."""
        root = os.path.abspath(root)
        if not os.path.isdir(root):
            raise ValueError(f"not a directory: {root}")
        chunks, files = [], 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for name in sorted(filenames):
                if os.path.splitext(name)[1].lower() not in EXTENSIONS:
                    continue
                path = os.path.join(dirpath, name)
                if os.path.getsize(path) > self.max_file_bytes:
                    continue
                try:
                    with open(path, encoding="utf-8", errors="strict") as fh:
                        lines = fh.read().splitlines()
                except (OSError, UnicodeDecodeError):
                    continue
                files += 1
                rel = os.path.relpath(path, root)
                chunks.extend(self.chunk_file(rel, lines))
        return chunks, files

    def chunk_file(self, rel_path, lines):
        starts = [i for i, ln in enumerate(lines) if DEF_RE.match(ln)]
        if not starts:
            return self._windows(rel_path, lines, 0, len(lines), "")
        chunks = []
        if starts[0] > 0:  # imports / module header before first definition
            chunks += self._windows(rel_path, lines, 0, starts[0], "<module>")
        for idx, start in enumerate(starts):
            end = starts[idx + 1] if idx + 1 < len(starts) else len(lines)
            m = DEF_RE.match(lines[start])
            symbol = (m.group(1) if m and m.group(1) else "").strip()
            chunks += self._windows(rel_path, lines, start, end, symbol)
        return [c for c in chunks if c.text.strip()]

    def _windows(self, rel_path, lines, start, end, symbol):
        out = []
        for s in range(start, end, MAX_CHUNK_LINES):
            e = min(s + MAX_CHUNK_LINES, end)
            text = "\n".join(lines[s:e]).rstrip()
            if text.strip():
                out.append(Chunk(file=rel_path, start_line=s + 1, end_line=e,
                                 text=text, symbol=symbol))
        return out
