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
    # Public demo mode (hosted, unauthenticated): indexing is restricted to
    # the bundled sample_repo, the sample is auto-indexed when the index is
    # empty (serverless instances do not share state), and review diffs get
    # a smaller cap. Local runs leave this off.
    public_demo: bool = field(
        default_factory=lambda: _env_bool("PUBLIC_DEMO"))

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

    @classmethod
    def from_env(cls):
        return cls()
