"""Indexer agent: scan a repo, chunk code by function/class where possible,
fall back to fixed-size windows, keep exact 1-based line ranges for citations.

Two inputs, one chunker:
- ``scan`` / ``scan_detailed`` read a local directory (the ``/api/index``
  path, already confined to INDEX_ROOT by the service).
- ``chunk_memory`` chunks ``{relative_path: text}`` held in memory, which
  is how GitHub/ZIP imports are indexed: imported code is never written
  to disk.

Safety boundary, shared by both inputs through ``skip_reason`` and
``filter_secret_content``: symlinks are never followed; hidden files,
vendor/dependency/build directories, nested archives and unsupported
extensions are skipped and counted; secret-looking paths are skipped at
*every* path segment (a ``credentials/`` or ``.aws/`` directory anywhere
in the tree, ``.env*``/``*.pem``/``*.key`` under any suffix chain, broad
secret stems in non-code files); and file *contents* are scanned, so a
private-key block or a high-confidence token (AWS ``AKIA...``, ``sk-...``,
GitHub/Slack/Google tokens, credentialed URLs) drops the whole file,
while a generic ``api_key = "..."`` / ``password: ...`` assignment has
its value redacted in place (line numbers preserved for citations).
Either way the file counts once under ``skipped.secret`` and the secret
text never reaches the chunks or the file viewer. Binary content (NUL
bytes or non-UTF-8) is detected on the bytes actually read, not trusted
from the extension. Unicode format characters (category Cf, e.g.
zero-width and bidi controls) are stripped from indexed paths so a
filename cannot disguise itself in the UI.
"""
import os
import re
import unicodedata

from ..models import Chunk

EXTENSIONS = {".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".go", ".rb",
              ".md", ".txt", ".sql", ".html", ".css"}
CODE_EXTENSIONS = {".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".go",
                   ".rb"}
SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", "__pycache__", "venv",
             ".venv", "vendor", "dist", "build", "target", ".next", ".tox",
             ".mypy_cache", ".pytest_cache", "coverage", ".idea", ".vscode"}
ARCHIVE_EXTENSIONS = {".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z",
                      ".rar", ".jar", ".war", ".ear"}
# Skipped-count keys reported by every import/index response. All keys
# are always present (zero-filled) so clients can render them blindly.
SKIP_KEYS = ("secret", "binary", "vendor", "hidden", "unsupported",
             "too_large", "symlink", "duplicate", "archive",
             "unsafe_path", "special")

# Directory names that make everything under them secret, at any depth.
SECRET_DIRS = {
    "credentials", "credential", "secrets", "secret", ".aws", ".ssh",
    ".gnupg", ".gpg", ".azure", ".kube", ".docker", "private",
    "private-keys", "private_keys", ".private", "keystore", "keystores",
    ".password-store", "vault-secrets",
}
_SECRET_BASENAMES = {
    "credentials", "credentials.json", ".credentials", ".npmrc",
    ".pypirc", ".netrc", ".git-credentials", "service-account.json",
    ".dockercfg", ".authinfo", ".pgpass", ".htpasswd", "htpasswd",
    "auth.json", ".my.cnf", "wp-config.php", "shadow",
}
# Secret if any dot-separated suffix in the name matches, so
# cert.pem.py and key.pem.bak are still secret.
_SECRET_SUFFIX_PARTS = {
    "pem", "key", "p12", "pfx", "keystore", "jks", "ppk", "kdbx",
    "ovpn", "asc", "gpg", "pgp", "der", "crt-key",
}
_SECRET_PREFIXES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
                    "id_ecdsa_sk", "id_ed25519_sk", "private_key",
                    "private-key", "service-account", "service_account",
                    "firebase-adminsdk", "google-credentials",
                    "aws-credentials", "credentials-",
                    "credentials_")
# Broad stems: in a non-code file (notes/config/data) any of these as a
# name token means the file is treated as a secret dump. Code files
# named auth.py / token.py / secrets.py stay indexable; their contents
# are still scanned line by line.
_SECRET_STEM_TOKENS = {
    "secret", "secrets", "credential", "credentials", "password",
    "passwd", "passwords", "pwd", "token", "tokens", "apikey", "api-key", "api_key",
    "privatekey", "private-key", "private_key", "accesskey",
    "access-key", "access_key", "authkey", "sessionkey", "private",
}
# Top-level-ish definitions across the supported languages.
DEF_RE = re.compile(
    r"^\s*(?:async\s+def|def|class|function|func|public\s+[\w<>\[\]]+\s+\w+|"
    r"const\s+\w+\s*=\s*(?:async\s*)?\()\s*([A-Za-z_][\w]*)?")
DECORATOR_RE = re.compile(r"^\s*@[\w.]+")
MAX_CHUNK_LINES = 60


def empty_skipped():
    return {key: 0 for key in SKIP_KEYS}


def strip_format_chars(text):
    """Remove Unicode Cf (format) chars: zero-width, bidi controls..."""
    return "".join(c for c in (text or "")
                   if unicodedata.category(c) != "Cf")


def is_secret_name(basename):
    name = strip_format_chars(basename).lower()
    if not name:
        return False
    if name.startswith(".env") or ".env." in name or name == "env.local":
        return True
    if name in _SECRET_BASENAMES or name in SECRET_DIRS:
        return True
    if name.startswith(_SECRET_PREFIXES):
        return True
    if "_private_key" in name or "-private-key" in name:
        return True
    if name.endswith(("_rsa", "_dsa", "_ecdsa", "_ed25519")):
        return True
    parts = name.split(".")
    if any(part in _SECRET_SUFFIX_PARTS for part in parts[1:]):
        return True
    stem, ext = os.path.splitext(name)
    if ext not in CODE_EXTENSIONS:
        tokens = [t for t in re.split(r"[-_.]+", stem) if t]
        joined = "-".join(tokens)
        if any(t in _SECRET_STEM_TOKENS for t in tokens) \
                or joined in _SECRET_STEM_TOKENS:
            return True
        # api_key.txt style: underscore-joined token pairs.
        if any(pair in _SECRET_STEM_TOKENS for pair in
               ("_".join(tokens[i:i + 2])
                for i in range(len(tokens) - 1))):
            return True
    return False


def is_secret_segment(segment):
    """True if one path segment (dir or file) marks the path secret."""
    name = strip_format_chars(segment).lower()
    if name in SECRET_DIRS:
        return True
    if name.startswith(("credentials-", "credentials_", "secrets-",
                        "secrets_", "private-", "private_")) \
            and "." not in name:
        return True
    return is_secret_name(segment)


def skip_reason(rel_path):
    """Why a relative path must not be indexed, or None if it may be.

    ``rel_path`` uses forward slashes. Every segment is checked for
    secrets, not just the basename: ``a/credentials/b.py`` and
    ``x/.aws/config.txt`` are secret. Precedence matters for the
    reported counts: a secret inside node_modules counts as secret, a
    vendored .env counts as secret, hidden beats unsupported.
    """
    parts = [p for p in rel_path.split("/") if p not in ("", ".")]
    if not parts:
        return "unsafe_path"
    if any(is_secret_segment(p) for p in parts):
        return "secret"
    if any(p in SKIP_DIRS for p in parts[:-1]):
        return "vendor"
    if any(p.startswith(".") for p in parts):
        return "hidden"
    ext = os.path.splitext(parts[-1])[1].lower()
    if ext in ARCHIVE_EXTENSIONS:
        return "archive"
    if ext not in EXTENSIONS:
        return "unsupported"
    return None


def decode_text(raw):
    """Decode file bytes as UTF-8 text, or return None if binary."""
    if b"\x00" in raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


# --- content scanning ---------------------------------------------------
# Whole-file drops: material that is a secret wherever it appears.
_DROP_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"-----BEGIN OPENSSH PRIVATE" r" KEY-----"),
    re.compile(r"-----BEGIN PGP PRIVATE" r" KEY BLOCK-----"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bsk-(?:proj-|ant-|live-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
               r"\.[A-Za-z0-9_-]{10,}\b"),
    # scheme://user:password@host with a non-placeholder password.
    re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:"
               r"(?![<\[{]|example|password|changeme|xxx|\*\*\*)"
               r"[^/\s@]{4,}@"),
)
# Generic credential assignment: keyword, separator, literal value.
# Covers code (API_KEY = "..."), JSON ("password": "..."), YAML/TOML
# (password: ...) and env style (PASSWORD=...). The value group is what
# gets redacted; references (os.environ, process.env, ${...}, a bare
# identifier, a call) and obvious placeholders are left alone.
_ASSIGN_RE = re.compile(
    r"(?i)(?P<key>[\"']?(?:[A-Za-z0-9_-]*?"
    r"(?:api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret"
    r"|secret[_-]?key|private[_-]?key|password|passwd|secret|token)"
    r"[A-Za-z0-9_-]*)[\"']?)"
    r"(?P<sep>(?:[ \t]*:[ \t]*[A-Za-z_][\w.\[\]]+)?[ \t]*[:=][ \t]*)"
    r"(?P<value>\"[^\"\n]{8,}\"|'[^'\n]{8,}'|[^\s\"\',}\]]{8,})")
_PLACEHOLDER_RE = re.compile(
    r"(?i)example|placeholder|changeme|change-me|your[-_]|demo|sample"
    r"|test|dummy|fake|redacted|xxxx|\*\*\*|<[^>]*>|\$\{|os\.environ"
    r"|getenv|process\.env|environ\.get|settings\.|config\.|None|null"
    r"|true|false")


def filter_secret_content(text, rel_path=None):
    """Return (clean_text_or_None, hit_bool) for one file's contents.

    None means drop the whole file (private key / known token shape).
    Otherwise credential-assignment values are replaced with
    ``[REDACTED]`` in place, preserving line count so citations and the
    file viewer stay aligned. ``hit_bool`` tells the caller to count
    the file once under ``skipped.secret``.
    """
    for pattern in _DROP_PATTERNS:
        if pattern.search(text):
            return None, True
    ext = os.path.splitext(rel_path or "")[1].lower()
    non_code = ext not in CODE_EXTENSIONS
    hit = False
    # Authorization: Bearer <token> and HTML password value="...".
    bearer = re.compile(
        r"(?i)(authorization\s*:\s*bearer\s+)"
        r"(?![<\[{]|example|placeholder|your[-_]|xxx)"
        r"[A-Za-z0-9._~+/=-]{16,}")
    text, n = bearer.subn(r"\1[REDACTED]", text)
    hit = hit or bool(n)
    html_value = re.compile(
        r"(?i)((?:password|api[_-]?key|secret|token)[^>\n]{0,80}?"
        r"value\s*=\s*)(\"|')(?![<\[{]|example|placeholder|demo|test)"
        r"[^\"\'\n]{8,}?\2")
    text, n = html_value.subn(r"\1\2[REDACTED]\2", text)
    hit = hit or bool(n)

    def redact(match):
        nonlocal hit
        value = match.group("value")
        inner = value.strip("\"'")
        if len(inner) < 8 or _PLACEHOLDER_RE.search(inner):
            return match.group(0)
        if value[0] not in "\"'":
            # Unquoted: in config/notes (or after a YAML/JSON colon)
            # this is literal data. In code after "=" a bare
            # identifier/attribute/call is a reference, not a secret,
            # unless the key is an ALL_CAPS constant/env name.
            key = match.group("key").strip("\"'")
            sep = match.group("sep")
            literal = non_code or ("=" not in sep and ":" in sep) \
                or key.upper() == key
            if not literal and re.fullmatch(
                    r"[A-Za-z_][\w.]*(\(.*\))?", inner):
                return match.group(0)
            if "(" in inner:
                return match.group(0)  # a call, e.g. token_urlsafe(32)
        hit = True
        quote = value[0] if value[0] in "\"'" else ""
        return (f"{match.group('key')}{match.group('sep')}"
                f"{quote}[REDACTED]{quote}")

    cleaned = _ASSIGN_RE.sub(redact, text)
    return cleaned, hit


def _inside(path, root):
    return os.path.commonpath([path, root]) == root


class Indexer:
    def __init__(self, max_file_bytes=262144, max_files=5000,
                 max_total_text_bytes=5 * 1024 * 1024,
                 max_entries=10000):
        self.max_file_bytes = max_file_bytes
        self.max_files = max_files
        self.max_total_text_bytes = max_total_text_bytes
        self.max_entries = max_entries

    def scan(self, root):
        """Return (chunks, files_scanned). Paths are relative to root."""
        detailed = self.scan_detailed(root)
        return detailed["chunks"], len(detailed["files"])

    def scan_detailed(self, root, max_files=None,
                      max_total_text_bytes=None, max_entries=None):
        """Read a local directory into memory and chunk it.

        Returns {"chunks", "files": {rel_path: text}, "skipped"}.
        Pruned directories (secret/vendor/hidden/symlink) count as one
        skipped entry each; their contents are never walked. Raises
        ValueError when the indexable-file, total-text or walked-entry
        cap is exceeded instead of silently truncating the index; the
        service passes the same ImportLimits caps used for zip/GitHub
        imports, so local indexing is bounded identically.
        """
        root = os.path.realpath(root)
        if not os.path.isdir(root):
            raise ValueError("not a directory under INDEX_ROOT")
        limit = self.max_files if max_files is None else max_files
        text_cap = (self.max_total_text_bytes
                    if max_total_text_bytes is None
                    else max_total_text_bytes)
        entry_cap = self.max_entries if max_entries is None \
            else max_entries
        skipped = empty_skipped()
        files = {}
        total_text = 0
        entries_seen = 0
        for dirpath, dirnames, filenames in os.walk(root):
            entries_seen += len(dirnames) + len(filenames)
            if entry_cap is not None and entries_seen > entry_cap:
                raise ValueError(
                    f"more than {entry_cap} entries; "
                    "index a smaller directory")
            kept = []
            for d in sorted(dirnames):
                full = os.path.join(dirpath, d)
                if os.path.islink(full):
                    skipped["symlink"] += 1
                elif is_secret_segment(d):
                    skipped["secret"] += 1
                elif d in SKIP_DIRS:
                    skipped["vendor"] += 1
                elif d.startswith("."):
                    skipped["hidden"] += 1
                else:
                    kept.append(d)
            dirnames[:] = kept
            for name in sorted(filenames):
                path = os.path.join(dirpath, name)
                rel = os.path.relpath(path, root).replace(os.sep, "/")
                rel = "/".join(strip_format_chars(p)
                               for p in rel.split("/"))
                if not all(rel.split("/")):
                    skipped["unsafe_path"] += 1
                    continue
                if os.path.islink(path):
                    skipped["symlink"] += 1
                    continue
                reason = skip_reason(rel)
                if reason:
                    skipped[reason] += 1
                    continue
                if rel in files:
                    skipped["duplicate"] += 1
                    continue
                real = os.path.realpath(path)
                if not _inside(real, root):
                    skipped["unsafe_path"] += 1
                    continue
                try:
                    if os.path.getsize(real) > self.max_file_bytes:
                        skipped["too_large"] += 1
                        continue
                    with open(real, "rb") as fh:
                        raw = fh.read(self.max_file_bytes + 1)
                except OSError:
                    skipped["binary"] += 1
                    continue
                if len(raw) > self.max_file_bytes:
                    skipped["too_large"] += 1
                    continue
                text = decode_text(raw)
                if text is None:
                    skipped["binary"] += 1
                    continue
                text, secret_hit = filter_secret_content(text, rel)
                if text is None:
                    skipped["secret"] += 1
                    continue
                if secret_hit:
                    skipped["secret"] += 1
                if len(files) >= limit:
                    raise ValueError(
                        f"more than {limit} indexable files; "
                        "index a smaller directory")
                total_text += len(raw)
                if text_cap is not None and total_text > text_cap:
                    raise ValueError(
                        "indexed text exceeds "
                        f"{text_cap} bytes")
                files[rel] = text
        return {"chunks": self.chunk_memory(files), "files": files,
                "skipped": skipped}

    def chunk_memory(self, files):
        """Chunk ``{relative_path: text}`` held in memory.

        Paths must already be normalized relative paths (the importer
        guarantees this); anything absolute or containing ``..`` is a
        programming error, not user input, so it raises. Defense in
        depth: secret paths and secret content are filtered here too,
        so no caller can chunk a secret by handing it over directly.
        """
        chunks = []
        for rel_path in sorted(files):
            parts = rel_path.split("/")
            if (not rel_path or rel_path.startswith("/")
                    or ".." in parts or "\\" in rel_path):
                raise ValueError(f"unsafe in-memory path: {rel_path!r}")
            if skip_reason(rel_path) == "secret":
                continue
            text, _hit = filter_secret_content(files[rel_path], rel_path)
            if text is None:
                continue
            chunks.extend(
                self.chunk_file(rel_path, text.splitlines()))
        return chunks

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
