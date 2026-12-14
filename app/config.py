"""Configuration from environment variables only.

Values are read when a Config is constructed (not at import time), so
``Config.from_env()`` always reflects the current environment. No ``.env``
file is loaded by the app itself: export variables in the shell for local
runs, or let Docker Compose read ``.env`` for interpolation.
"""
import os
from dataclasses import dataclass, field

# Repository root (parent of the app package). Default INDEX_ROOT and the
# default SQLite file are anchored here so the app behaves the same no
# matter which directory uvicorn is launched from.
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _env(name, default=""):
    value = os.getenv(name, default)
    return value.strip() if isinstance(value, str) else value


def _env_bool(name, default=False):
    raw = os.getenv(name, "")
    if not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name, default):
    raw = os.getenv(name, "")
    if not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None
    if value <= 0:
        raise ValueError(f"{name} must be positive, got {value}")
    return value


@dataclass
class Config:
    # LLM_PROVIDER: gemini (preferred) | mock | openai | claude.
    # Keys come from env only, never from code or committed files.
    llm_provider: str = field(
        default_factory=lambda: _env("LLM_PROVIDER", "gemini").lower())
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL"))
    gemini_api_key: str = field(default_factory=lambda: _env("GEMINI_API_KEY"))
    openai_api_key: str = field(default_factory=lambda: _env("OPENAI_API_KEY"))
    anthropic_api_key: str = field(
        default_factory=lambda: _env("ANTHROPIC_API_KEY"))
    # Storage: sqlite:///<path>, :memory:, or postgresql://... (Compose).
    database_url: str = field(default_factory=lambda: _env(
        "DATABASE_URL",
        "sqlite:///" + os.path.join(REPO_ROOT, "codebase_ai.db")))
    # Cache: empty = in-memory; redis://... = Redis (Compose).
    redis_url: str = field(default_factory=lambda: _env("REDIS_URL"))
    # Only paths under this root may be indexed through the API.
    index_root: str = field(
        default_factory=lambda: _env("INDEX_ROOT") or REPO_ROOT)
    # Optional shared secret for the write/ask endpoints. Empty = no auth,
    # which is only appropriate for local use; set it before exposing the
    # service through a public reverse proxy.
    app_api_key: str = field(default_factory=lambda: _env("APP_API_KEY"))
    max_file_bytes: int = field(
        default_factory=lambda: _env_int("MAX_FILE_BYTES", 262144))
    max_index_files: int = field(
        default_factory=lambda: _env_int("MAX_INDEX_FILES", 5000))
    # Import caps (GitHub archive / ZIP upload). Sized for a 30s
    # serverless function: the archive, its uncompressed form, the
    # number of indexable files and the total indexed text are all
    # bounded before anything is chunked, and imported file contents
    # are held in memory only (never written to disk).
    import_max_archive_bytes: int = field(default_factory=lambda: _env_int(
        "IMPORT_MAX_ARCHIVE_BYTES", 10 * 1024 * 1024))
    import_max_uncompressed_bytes: int = field(
        default_factory=lambda: _env_int(
            "IMPORT_MAX_UNCOMPRESSED_BYTES", 25 * 1024 * 1024))
    import_max_files: int = field(
        default_factory=lambda: _env_int("IMPORT_MAX_FILES", 500))
    import_max_entries: int = field(
        default_factory=lambda: _env_int("IMPORT_MAX_ENTRIES", 10000))
    import_max_total_text_bytes: int = field(
        default_factory=lambda: _env_int(
            "IMPORT_MAX_TOTAL_TEXT_BYTES", 5 * 1024 * 1024))
    # Per-request timeout for the GitHub API / archive download.
    github_timeout_seconds: int = field(
        default_factory=lambda: _env_int("GITHUB_TIMEOUT_SECONDS", 10))
    # Total wall-clock budget for a GitHub import (metadata + archive),
    # so two slow requests cannot each spend the per-request timeout.
    github_total_timeout_seconds: int = field(
        default_factory=lambda: _env_int(
            "GITHUB_TOTAL_TIMEOUT_SECONDS", 25))
    # Per-session workspaces: idle TTL and LRU cap per process instance.
    workspace_ttl_seconds: int = field(
        default_factory=lambda: _env_int("WORKSPACE_TTL_SECONDS", 1800))
    workspace_max_count: int = field(
        default_factory=lambda: _env_int("WORKSPACE_MAX_COUNT", 20))
    # ASGI request-body cap, enforced before routing/parsing.
    max_request_body_bytes: int = field(
        default_factory=lambda: _env_int(
            "MAX_REQUEST_BODY_BYTES", 11 * 1024 * 1024))
    # Per-IP token buckets (imports/ask/evaluate/review). On by
    # default; RATE_LIMIT_ENABLED=0 is for local test runs only.
    rate_limit_enabled: bool = field(
        default_factory=lambda: _env_bool("RATE_LIMIT_ENABLED", True))
    # Only behind a proxy that strips/overwrites X-Forwarded-For.
    # PUBLIC_DEMO (hosted behind the platform proxy) implies this.
    trust_proxy: bool = field(
        default_factory=lambda: _env_bool("TRUST_PROXY"))
    # Public demo mode (hosted, unauthenticated): local-path indexing is
    # restricted to the bundled sample_repo (GitHub/ZIP imports are the
    # way to bring other code in), API docs are disabled, workspaces are
    # forced in-memory, X-Forwarded-For is trusted for rate limiting
    # (the platform proxy sets it), and review diffs get a smaller cap.
    # Nothing is auto-indexed: every workspace is created by an import
    # call that returns its unique source_id to the creator only.
    # Fail closed on Vercel even if PUBLIC_DEMO was not set in the
    # project env: the platform sets VERCEL=1 itself. An explicit
    # PUBLIC_DEMO=0 still overrides.
    public_demo: bool = field(
        default_factory=lambda: _env_bool(
            "PUBLIC_DEMO", default=bool(os.getenv("VERCEL"))))

    def __post_init__(self):
        self.llm_provider = (self.llm_provider or "gemini").strip().lower()
        if not self.index_root:
            self.index_root = REPO_ROOT
        elif not os.path.isabs(self.index_root):
            self.index_root = os.path.join(REPO_ROOT, self.index_root)
        if not (self.database_url or "").strip():
            self.database_url = "sqlite:///" + os.path.join(
                REPO_ROOT, "codebase_ai.db")
        if self.max_file_bytes <= 0 or self.max_index_files <= 0:
            raise ValueError("max_file_bytes and max_index_files must be > 0")
        for name in ("import_max_archive_bytes",
                     "import_max_uncompressed_bytes", "import_max_files",
                     "import_max_entries", "import_max_total_text_bytes",
                     "github_timeout_seconds",
                     "github_total_timeout_seconds",
                     "workspace_ttl_seconds", "workspace_max_count",
                     "max_request_body_bytes"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be > 0")

    @classmethod
    def from_env(cls):
        return cls()
