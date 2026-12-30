from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# Look for .env in project root first, then backend/ as a fallback
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_ENV_FILES = (
    str(_PROJECT_ROOT / ".env"),
    str(_PROJECT_ROOT / "backend" / ".env"),
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_ENV_FILES,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # App metadata
    app_name: str = "RepoMind AI"
    app_version: str = "0.3.0"

    # Gemini API (Free Tier)
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_max_retries: int = 3
    gemini_timeout_seconds: float = 60.0
    gemini_min_call_interval_seconds: float = 2.0
    llm_max_source_chars: int = 45_000

    # Optional GitHub Personal Access Token (raises rate limit from 60 -> 5000 req/hr)
    github_token: str = ""

    # Local MongoDB (Phase 3)
    mongodb_uri: str = "mongodb://localhost:27017"
    mongodb_db_name: str = "repomind_ai"
    mongodb_collection_name: str = "analyses"
    mongodb_timeout_ms: int = 2000

    # Free-tier repo guardrails
    max_repo_size_kb: int = 15000
    max_files_to_fetch: int = 25
    max_file_size_bytes: int = 100_000
    max_total_chars: int = 120_000
    cache_ttl_seconds: int = 3600

    # HTTP / Retry settings
    github_timeout_seconds: float = 15.0
    github_max_retries: int = 3
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def has_github_token(self) -> bool:
        return bool(self.github_token and self.github_token.strip())

    @property
    def has_gemini_key(self) -> bool:
        key = self.gemini_api_key.strip()
        return bool(key and key != "your_gemini_api_key_here")


@lru_cache
def get_settings() -> Settings:
    return Settings()
