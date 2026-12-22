"""Environment-based configuration (12-factor). Every setting can be overridden by
an environment variable of the same name (case-insensitive) or by `.env`."""
from __future__ import annotations

import json
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- application -------------------------------------------------------
    app_name: str = "Wines AI Platform Agent"
    environment: Literal["local", "test", "staging", "production"] = "local"
    log_level: str = "INFO"
    log_json: bool = True
    api_prefix: str = "/api/v1"
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:3000", "http://localhost:5173", "http://127.0.0.1:5173"])
    # Empty = real clock (demos rebase the seed onto today, see scripts/load_seed.py).
    # Tests freeze it at SEED_REFERENCE_NOW (2026-11-19), the seed's original dates.
    reference_now: datetime | None = None

    # --- database ----------------------------------------------------------
    database_url: str = "postgresql+asyncpg://wines:wines@localhost:5432/wines_agent"
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_timeout_s: float = 10.0
    db_echo: bool = False

    # --- auth --------------------------------------------------------------
    jwt_secret: SecretStr = SecretStr("change-me-in-every-environment-0123456789")
    jwt_algorithm: str = "HS256"
    jwt_issuer: str = "wines-ai-platform"
    jwt_audience: str = "wines-ai-api"
    access_token_ttl_s: int = 3600
    agent_token_ttl_s: int = 300
    enable_dev_auth: bool = True  # POST /auth/dev-token; must be False in production

    # --- rate limiting -----------------------------------------------------
    rate_limit_backend: Literal["memory", "redis"] = "memory"
    redis_url: str = "redis://localhost:6379/0"
    rate_limit_tool_per_minute: int = 240
    rate_limit_chat_per_minute: int = 30

    # --- knowledge base / RAG ----------------------------------------------
    kb_path: Path = ROOT_DIR / "_KB"
    kb_top_k: int = 4
    # "ollama": hybrid search (pgvector + BM25) with local nomic-embed-text; "none": BM25 only
    kb_embedding_provider: Literal["ollama", "none"] = "ollama"
    kb_embedding_model: str = "nomic-embed-text"
    kb_embedding_dim: int = 768
    ollama_base_url: str = "http://localhost:11434"
    kb_embedding_timeout_s: float = 10.0
    kb_min_similarity: float = 0.63  # calibrated 2026-12-04, see AGENT_HARNESS_PLAN §19

    # --- tool API client (agent -> Category 1 APIs) ------------------------
    tool_api_base_url: str | None = None  # None = in-process ASGI transport
    tool_api_timeout_s: float = 8.0
    tool_api_max_retries: int = 2
    circuit_breaker_failure_threshold: int = 5
    circuit_breaker_reset_s: float = 30.0

    # --- model gateway (app/agent/harness/gateway/) ------------------------------------
    # Offered models = the approved list below whose provider has a key (AGENT_DESIGN D-4).
    anthropic_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    agent_models_enabled: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["claude-sonnet-5-5", "claude-haiku-5-5", "gpt-6.2-sol", "gpt-6-luna"])
    agent_default_model: str = "claude-sonnet-5-5"
    # The rule-based planner as an explicit, selectable "rule-based" model (never in production).
    agent_offline_model: bool = True
    anthropic_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    anthropic_max_tokens: int = 16000
    openai_reasoning_effort: Literal["low", "medium", "high"] = "medium"
    openai_max_tokens: int = 16000
    llm_timeout_s: float = 45.0  # per model call, one retry; nests under the run timeout
    # Local chat models served by Ollama (OLLAMA_BASE_URL), e.g. "qwen3:8b,llama3.1:8b". Empty = none.
    # Listing a model approves it. The agent loop needs tool calling: check `ollama show <model>`.
    ollama_chat_models: Annotated[list[str], NoDecode] = Field(default_factory=list)
    ollama_context_window: int = 32_768
    ollama_max_tokens: int = 4_000
    # Per-customer daily limit on chat messages (0 = off)
    agent_daily_messages_per_customer: int = 200

    # --- harness: loop, history, context engineering, decision log -----------
    agent_max_iterations: int = 10
    agent_run_timeout_s: float = 150.0
    agent_history_turns: int = 10           # safety cap on turns loaded from the DB
    agent_history_turn_limit: int = 5       # compress when prior turns exceed this
    agent_history_verbatim_turns: int = 2   # turns kept verbatim next to the summary
    agent_context_budget_tokens: int = 64_000
    agent_tool_budget_share: float = 0.20   # tool inventory + tool results
    agent_summary_max_tokens: int = 2_000
    agent_decision_log_path: Path | None = None  # unset = off

    # --- chat streaming (POST /agent/chat/stream) ---------------------------
    # The agent returns its answer whole, so the stream sends it in word chunks.
    chat_stream_chunk_words: int = 4
    chat_stream_chunk_delay_ms: int = 15  # 0 = send every chunk at once
    chat_stream_heartbeat_s: float = 15.0

    # Placeholder host for signed claim-photo upload links (object storage front end)
    evidence_upload_base_url: str = "https://uploads.example.com/claims"

    # --- business authority limits (mirror DB CHECKs; KB A-60 / A-61) -------
    agent_refund_limit_cents: int = 15000
    agent_goodwill_limit_cents: int = 1500

    @field_validator("ollama_chat_models")
    @classmethod
    def _model_ids_fit(cls, v: list[str]) -> list[str]:
        too_long = [m for m in v if len(m) > 60]  # agent_runs.model is VARCHAR(60)
        if too_long:
            raise ValueError(f"Ollama model names longer than 60 characters: {too_long}")
        return v

    @field_validator("cors_origins", "agent_models_enabled", "ollama_chat_models", mode="before")
    @classmethod
    def _split_origins(cls, v: object) -> object:
        """Env values may be a JSON list or comma-separated (NoDecode: pydantic-settings
        would otherwise JSON-decode first and reject `a,b`)."""
        if isinstance(v, str):
            v = v.strip()
            if v.startswith("["):
                return json.loads(v)
            return [o.strip() for o in v.split(",") if o.strip()]
        return v

    @field_validator("anthropic_api_key", "openai_api_key", "agent_decision_log_path", "reference_now", mode="before")
    @classmethod
    def _blank_is_unset(cls, v: object) -> object:
        """`KEY=` in .env or `${KEY:-}` in compose means "not set", not an empty secret or path."""
        return None if isinstance(v, str) and not v.strip() else v

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    if settings.is_production:
        if settings.enable_dev_auth:
            raise RuntimeError("ENABLE_DEV_AUTH must be false in production")
        if settings.jwt_secret.get_secret_value().startswith("change-me"):
            raise RuntimeError("JWT_SECRET must be set in production")
    return settings
