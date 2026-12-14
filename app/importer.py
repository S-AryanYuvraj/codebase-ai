"""Import inputs: public GitHub repo, uploaded ZIP, bundled sample.

Everything imported is held in memory as ``{relative_path: text}`` and
chunked by the indexer; nothing is extracted to disk, so zip-slip has
nowhere to land even before the path checks below reject it.

GitHub boundary (SSRF): the only URLs ever fetched are constructed
here from a strictly validated ``owner``/``repo``/``ref`` and point at
``api.github.com``; redirects are followed only to ``api.github.com``
or ``codeload.github.com`` over HTTPS with no credentials and no
non-standard port. No token is sent, so private repos simply 404.
Downloads stream with a hard size cap and a per-request timeout.

ZIP boundary: the entry count is prechecked from the End Of Central
Directory record before the central directory is even parsed, then
total uncompressed size and per-entry compression ratio are checked
from the central directory before any entry is decompressed; only
indexable files are read, each with a streaming cap, and secret
(path-segment and content scan) / binary / vendor / hidden / symlink /
duplicate / nested-archive entries are skipped and counted. A common
top-level folder is stripped only when it is not itself a secret,
hidden or vendor directory, so stripping can never launder
``credentials/`` content into indexable paths.
"""
import io
import json
import re
import socket
import stat
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from dataclasses import dataclass

from .agents.indexer import (SKIP_DIRS, decode_text, empty_skipped,
                            filter_secret_content, is_secret_segment,
                            skip_reason, strip_format_chars)

ALLOWED_GITHUB_HOSTS = {"api.github.com", "codeload.github.com"}
MAX_COMPRESSION_RATIO = 100
_RATIO_MIN_BYTES = 1024 * 1024
_METADATA_MAX_BYTES = 1024 * 1024
_READ_CHUNK = 64 * 1024

_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_REF_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class ImportFailure(Exception):
    """An import/workspace failure with an HTTP status and stable code."""

    def __init__(self, status, code, message, skipped=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.skipped = skipped

    def detail(self):
        detail = {"code": self.code, "message": self.message}
        if self.skipped is not None:
            detail["skipped"] = self.skipped
        return detail


class WorkspaceExpired(ImportFailure):
    """The client's source_id is not the workspace on this instance.

    Serverless instances do not share state, so an imported workspace
    can be gone by the next request. That must surface as an explicit
    re-import prompt, never as silently answering from the sample.
    """

    def __init__(self, message="workspace expired; import the source again"):
        super().__init__(409, "workspace_expired", message)


@dataclass
class ImportLimits:
    max_archive_bytes: int
    max_uncompressed_bytes: int
    max_files: int
    max_entries: int
    max_total_text_bytes: int
    max_file_bytes: int
    github_timeout_seconds: int = 10
    # Total wall-clock budget across metadata + archive requests.
    github_total_timeout_seconds: float = 25

    @classmethod
    def from_config(cls, config):
        return cls(
            max_archive_bytes=config.import_max_archive_bytes,
            max_uncompressed_bytes=config.import_max_uncompressed_bytes,
            max_files=config.import_max_files,
            max_entries=config.import_max_entries,
            max_total_text_bytes=config.import_max_total_text_bytes,
            max_file_bytes=config.max_file_bytes,
            github_timeout_seconds=config.github_timeout_seconds,
            github_total_timeout_seconds=getattr(
                config, "github_total_timeout_seconds", 25))


@dataclass
class GitHubTarget:
    owner: str
    repo: str
    ref: str | None = None

    @property
    def label(self):
        return f"{self.owner}/{self.repo}"

    @property
    def url(self):
        base = f"https://github.com/{self.owner}/{self.repo}"
        return f"{base}/tree/{self.ref}" if self.ref else base


def valid_ref(ref):
    """Strict git-ref shape: slash-separated safe segments only."""
    if not ref or len(ref) > 200 or ref in ("@", "HEAD"):
        return False
    if ref.startswith("/") or ref.endswith("/") or ".." in ref:
        return False
    for segment in ref.split("/"):
        if not _REF_SEGMENT_RE.match(segment):
            return False
        if segment.startswith((".", "-")) or segment.endswith(".lock"):
            return False
        if segment.endswith("."):
            return False
    return True


def parse_github_url(url):
    """Parse https://github.com/owner/repo[.git][/tree/ref] strictly.

    Anything else (other hosts, http, credentials, ports, query,
    fragment, percent-encoding, extra path segments) is a 422. The
    ref is the whole remainder after /tree/, so branch names with
    slashes work; a /tree/<branch>/<subdir> URL therefore names a
    ref that will 404 rather than silently importing a subdir.
    """
    def invalid():
        raise ImportFailure(
            422, "invalid_github_url",
            "expected https://github.com/owner/repo or "
            "https://github.com/owner/repo/tree/<branch>")

    if not isinstance(url, str):
        invalid()
    url = url.strip()
    if (not url or len(url) > 1000 or "%" in url or "\\" in url
            or any(ord(c) < 0x20 or c == " " for c in url)):
        invalid()
    try:
        parsed = urllib.parse.urlparse(url)
        port = parsed.port
    except ValueError:
        invalid()
    if (parsed.scheme != "https" or parsed.netloc.lower() != "github.com"
            or parsed.hostname != "github.com" or parsed.username
            or parsed.password or port is not None
            or parsed.query or parsed.fragment):
        invalid()
    path = parsed.path
    if path.endswith("/") and len(path) > 1:
        path = path[:-1]
    segments = path.split("/")
    # ['', owner, repo] or ['', owner, repo, 'tree', ref...]
    if len(segments) < 3 or segments[0] != "" or not segments[1] \
            or not segments[2]:
        invalid()
    owner, repo = segments[1], segments[2]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if (not _OWNER_RE.match(owner) or "--" in owner
            or not _REPO_RE.match(repo) or repo in (".", "..")
            or set(repo) == {"."}):
        invalid()
    ref = None
    if len(segments) > 3:
        if segments[3] != "tree" or len(segments) < 5:
            invalid()
        ref = "/".join(segments[4:])
        if not valid_ref(ref):
            invalid()
    return GitHubTarget(owner=owner, repo=repo, ref=ref)


class _AllowedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only within GitHub's API/download hosts."""

    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            parsed = urllib.parse.urlparse(newurl)
            port = parsed.port
        except ValueError:
            parsed, port = None, None
        if (parsed is None or parsed.scheme != "https"
                or parsed.hostname not in ALLOWED_GITHUB_HOSTS
                or parsed.username or parsed.password
                or port not in (None, 443)):
            raise ImportFailure(
                502, "github_redirect_blocked",
                "GitHub redirected to an unexpected host; import aborted")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _map_github_status(status, headers):
    if status == 404:
        return ImportFailure(
            404, "github_not_found",
            "repository or ref not found; private repositories are "
            "not supported (no token is used)")
    if status in (403, 429):
        hint = ""
        retry = (headers or {}).get("Retry-After", "")
        reset = (headers or {}).get("X-RateLimit-Reset", "")
        if str(retry).isdigit():
            hint = f"; retry after {retry}s"
        elif str(reset).isdigit():
            hint = f"; rate limit resets at unix time {reset}"
        return ImportFailure(
            status, "github_rate_limited",
            "GitHub rate limit reached for unauthenticated requests"
            + hint)
    if status == 413:
        return ImportFailure(413, "archive_too_large",
                             "GitHub archive exceeds the size limit")
    return ImportFailure(502, "github_unavailable",
                         f"GitHub returned HTTP {status}")


def _github_get(opener, url, limits, max_bytes, too_large,
                deadline=None):
    """GET a URL we constructed, streaming with a hard cap.

    ``deadline`` (monotonic) bounds the whole import: the per-request
    socket timeout shrinks to whatever budget remains, and a download
    still streaming when the budget runs out is aborted.
    """
    def remaining():
        if deadline is None:
            return limits.github_timeout_seconds
        left = deadline - time.monotonic()
        if left <= 0:
            raise ImportFailure(
                504, "github_timeout",
                "GitHub import exceeded its total time budget; "
                "try again")
        return min(limits.github_timeout_seconds, left)

    request = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "CodebaseAI/2.0",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    try:
        response = opener.open(request, timeout=remaining())
    except urllib.error.HTTPError as exc:
        raise _map_github_status(exc.code, exc.headers) from None
    except (TimeoutError, socket.timeout):
        raise ImportFailure(
            504, "github_timeout",
            "GitHub did not respond in time; try again") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise ImportFailure(
                504, "github_timeout",
                "GitHub did not respond in time; try again") from None
        raise ImportFailure(
            502, "github_unavailable",
            "could not reach GitHub; try again") from None
    with response:
        status = getattr(response, "status", 200) or 200
        if status >= 400:
            raise _map_github_status(status, response.headers)
        final_url = response.geturl() if hasattr(response, "geturl") \
            else url
        parsed = urllib.parse.urlparse(final_url)
        if (parsed.scheme != "https"
                or parsed.hostname not in ALLOWED_GITHUB_HOSTS):
            raise ImportFailure(
                502, "github_redirect_blocked",
                "GitHub redirected to an unexpected host; import aborted")
        declared = (response.headers or {}).get("Content-Length", "")
        if str(declared).isdigit() and int(declared) > max_bytes:
            raise too_large()
        body = bytearray()
        try:
            while True:
                remaining()  # abort a slow-drip download at deadline
                chunk = response.read(_READ_CHUNK)
                if not chunk:
                    break
                body.extend(chunk)
                if len(body) > max_bytes:
                    raise too_large()
        except (TimeoutError, socket.timeout):
            raise ImportFailure(
                504, "github_timeout",
                "GitHub download timed out; try again") from None
        return bytes(body)


def fetch_github_archive(owner, repo, ref, limits, opener=None):
    """Return (archive_bytes, resolved_ref) for a public repo.

    Without a ref the default branch is resolved through the API
    first; with one, only the zipball download happens.
    """
    opener = opener or urllib.request.build_opener(
        _AllowedRedirectHandler())
    deadline = time.monotonic() + limits.github_total_timeout_seconds
    if ref is None:
        raw = _github_get(
            opener, f"https://api.github.com/repos/{owner}/{repo}",
            limits, _METADATA_MAX_BYTES,
            lambda: ImportFailure(502, "github_unavailable",
                                  "unexpected GitHub API response"),
            deadline=deadline)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ImportFailure(
                502, "github_unavailable",
                "unexpected GitHub API response") from None
        if not isinstance(payload, dict):
            raise ImportFailure(
                502, "github_unavailable",
                "unexpected GitHub API response")
        if payload.get("private"):
            raise _map_github_status(404, {})
        ref = payload.get("default_branch") or ""
        if not valid_ref(ref):
            raise ImportFailure(
                502, "github_unavailable",
                "GitHub did not report a usable default branch")
    quoted = urllib.parse.quote(ref, safe="/")
    archive = _github_get(
        opener,
        f"https://api.github.com/repos/{owner}/{repo}/zipball/{quoted}",
        limits, limits.max_archive_bytes,
        lambda: ImportFailure(
            413, "archive_too_large",
            f"repository archive exceeds "
            f"{limits.max_archive_bytes} bytes; import a smaller repo"),
        deadline=deadline)
    return archive, ref


def sanitize_zip_label(filename):
    """Display label for an uploaded ZIP: basename only, bounded."""
    name = (filename or "").replace("\\", "/").split("/")[-1].strip()
    name = strip_format_chars(name)
    name = "".join(c for c in name if ord(c) >= 0x20)
    return name[:200] or "upload.zip"


def _entry_parts(name):
    """Normalized path segments for a zip entry, or None if unsafe."""
    if (not name or len(name) > 1024 or "\\" in name
            or name.startswith("/") or _DRIVE_RE.match(name)
            or any(ord(c) < 0x20 for c in name)):
        return None
    raw_parts = name.split("/")
    if ".." in raw_parts:
        return None
    parts = [strip_format_chars(p) for p in raw_parts
             if p not in ("", ".")]
    if not parts or len(parts) > 32 or any(
            p in ("", ".", "..") for p in parts):
        return None
    return parts


def _eocd_entry_count(data):
    """Entry count from the End Of Central Directory record, or None.

    Reading the count from the EOCD tail lets us reject archives that
    declare more entries than the cap before zipfile parses (and
    allocates for) a huge central directory. Handles ZIP64 via its
    locator/record when the 16-bit count is saturated. Any malformed
    tail returns None and the normal zipfile path reports invalid_zip.
    """
    tail = data[-(22 + 65535):] if len(data) > 22 + 65535 else data
    base = len(data) - len(tail)
    pos = tail.rfind(b"PK\x05\x06")
    while pos != -1:
        if pos + 22 <= len(tail):
            comment_len = struct.unpack_from("<H", tail, pos + 20)[0]
            if base + pos + 22 + comment_len == len(data):
                count = struct.unpack_from("<H", tail, pos + 10)[0]
                if count != 0xFFFF:
                    return count
                # ZIP64: locator sits immediately before the EOCD.
                loc = base + pos - 20
                if loc >= 0 and data[loc:loc + 4] == b"PK\x06\x07":
                    rec = struct.unpack_from("<Q", data, loc + 8)[0]
                    if data[rec:rec + 4] == b"PK\x06\x06" \
                            and rec + 40 <= len(data):
                        return struct.unpack_from(
                            "<Q", data, rec + 32)[0]
                return None
        pos = tail.rfind(b"PK\x05\x06", 0, pos)
    return None


def extract_zip(data, limits):
    """Extract indexable files from ZIP bytes held in memory.

    Returns ({rel_path: text}, skipped_counts). Raises ImportFailure
    with 413 for size/count/ratio caps and 422 for archives that are
    invalid, encrypted, or contain nothing indexable. A single common
    top-level folder (GitHub archives always have one) is stripped.
    """
    if len(data) > limits.max_archive_bytes:
        raise ImportFailure(
            413, "archive_too_large",
            f"archive exceeds {limits.max_archive_bytes} bytes")
    declared = _eocd_entry_count(data)
    if declared is not None and declared > limits.max_entries:
        raise ImportFailure(
            413, "too_many_entries",
            f"archive declares more than {limits.max_entries} entries")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        infos = archive.infolist()
    except (zipfile.BadZipFile, EOFError, OSError, ValueError):
        raise ImportFailure(
            422, "invalid_zip",
            "file is not a readable ZIP archive") from None
    if len(infos) > limits.max_entries:
        raise ImportFailure(
            413, "too_many_entries",
            f"archive has more than {limits.max_entries} entries")
    total_uncompressed = sum(max(info.file_size, 0) for info in infos)
    if total_uncompressed > limits.max_uncompressed_bytes:
        raise ImportFailure(
            413, "uncompressed_too_large",
            f"archive expands beyond "
            f"{limits.max_uncompressed_bytes} bytes")
    for info in infos:
        if info.flag_bits & 0x1:
            raise ImportFailure(
                422, "encrypted_zip",
                "encrypted ZIP archives are not supported")
        if (info.file_size > _RATIO_MIN_BYTES
                and info.file_size
                > MAX_COMPRESSION_RATIO * max(info.compress_size, 1)):
            raise ImportFailure(
                413, "zip_bomb_suspected",
                "archive compression ratio is implausibly high; "
                "import aborted")

    skipped = empty_skipped()
    entries = []  # (info, parts) for safe, non-directory entries
    for info in infos:
        mode = info.external_attr >> 16
        file_type = stat.S_IFMT(mode) if mode else 0
        if info.is_dir() or file_type == stat.S_IFDIR:
            continue
        parts = _entry_parts(info.filename)
        if parts is None:
            skipped["unsafe_path"] += 1
            continue
        if file_type == stat.S_IFLNK:
            skipped["symlink"] += 1
            continue
        if file_type not in (0, stat.S_IFREG):
            skipped["special"] += 1
            continue
        if parts[0] == "__MACOSX":
            # macOS resource-fork sidecar; also must not block the
            # common-top-folder strip for the real content.
            skipped["vendor"] += 1
            continue
        entries.append((info, parts))

    # Strip one common top folder shared by every remaining entry,
    # unless that folder itself would be skipped (secret/hidden/
    # vendor): stripping must never launder credentials/, .aws/,
    # node_modules/ or .hidden/ content into indexable paths.
    if entries and all(len(parts) >= 2 for _info, parts in entries) \
            and len({parts[0] for _info, parts in entries}) == 1:
        top = entries[0][1][0]
        if not top.startswith(".") and top not in SKIP_DIRS \
                and not is_secret_segment(top):
            entries = [(info, parts[1:]) for info, parts in entries]

    files = {}
    seen = set()
    total_text = 0
    for info, parts in entries:
        rel = "/".join(parts)
        if rel in seen:
            skipped["duplicate"] += 1
            continue
        seen.add(rel)
        reason = skip_reason(rel)
        if reason:
            skipped[reason] += 1
            continue
        if info.file_size > limits.max_file_bytes:
            skipped["too_large"] += 1
            continue
        try:
            with archive.open(info) as handle:
                raw = handle.read(limits.max_file_bytes + 1)
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError,
                EOFError, OSError, ValueError, zlib.error) as exc:
            raise ImportFailure(
                422, "invalid_zip",
                f"could not read entry {rel!r} from the archive"
            ) from exc
        if len(raw) > limits.max_file_bytes:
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
        if len(files) >= limits.max_files:
            raise ImportFailure(
                413, "too_many_files",
                f"more than {limits.max_files} indexable files; "
                "import a smaller repo", skipped=skipped)
        total_text += len(raw)
        if total_text > limits.max_total_text_bytes:
            raise ImportFailure(
                413, "total_text_too_large",
                f"indexed text exceeds "
                f"{limits.max_total_text_bytes} bytes", skipped=skipped)
        files[rel] = text
    if not files or not any(text.strip() for text in files.values()):
        raise ImportFailure(
            422, "no_indexable_files",
            "archive contains no indexable source files "
            "(supported: .py .js .jsx .ts .tsx .java .go .rb .md "
            ".txt .sql .html .css)", skipped=skipped)
    return files, skipped
