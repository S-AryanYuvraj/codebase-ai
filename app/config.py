import os
from dataclasses import dataclass


@dataclass
class Config:
    # LLM_PROVIDER: mock | gemini | openai | claude. Keys come from env only.
    llm_provider: str = os.getenv("LLM_PROVIDER", "mock").lower()
    llm_model: str = os.getenv("LLM_MODEL", "")
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
    openai_api_key: str = os.getenv("OPENAI_API_KEY", "")
    anthropic_api_key: str = os.getenv("ANTHROPIC_API_KEY", "")
    # Local fallback first: SQLite file (or ":memory:"). Postgres runs via
    # docker-compose; see db/schema.sql. DATABASE_URL is read for deployment
    # wiring, SQLite stays the tested default so the app runs with no cloud.
    database_url: str = os.getenv("DATABASE_URL", "sqlite:///codebase_ai.db")
    redis_url: str = os.getenv("REDIS_URL", "")
    # Only paths under this root may be indexed through the API.
    index_root: str = os.getenv("INDEX_ROOT", os.getcwd())
    max_file_bytes: int = int(os.getenv("MAX_FILE_BYTES", "262144"))

    @classmethod
    def from_env(cls):
        return cls()
