"""Configuration management for JARVIS.

Settings are typed via pydantic-settings and loaded from the environment
(variables prefixed with ``JARVIS_``) and an optional ``.env`` file.
Secrets (API keys) must NOT be placed here or in ``.env`` for production
use — they belong to the DPAPI credential store in
:mod:`jarvis.security.credentials`.
"""

from __future__ import annotations

from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[3]


class Environment(str, Enum):
    """Runtime environment of the application."""

    DEVELOPMENT = "development"
    PRODUCTION = "production"


class Settings(BaseSettings):
    """Typed application settings (environment-first)."""

    model_config = SettingsConfigDict(
        env_prefix="JARVIS_",
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    # Application
    app_name: str = "JARVIS"
    environment: Environment = Environment.DEVELOPMENT

    # Logging
    log_level: str = "INFO"
    log_dir: Path = PROJECT_ROOT / "logs"

    # Database
    database_url: str = "postgresql+asyncpg://jarvis:jarvis@localhost:5432/jarvis"
    db_pool_size: int = 5
    db_max_overflow: int = 5
    db_pool_recycle_seconds: int = 300
    # Bounded database operations (Stage 2.8). The persistence deadline is the
    # outer application-level budget; the driver/pool/statement bounds keep a
    # single hung operation from outliving it by an unbounded margin.
    db_connect_timeout_seconds: float = Field(default=5.0, gt=0)
    db_pool_timeout_seconds: float = Field(default=3.0, gt=0)
    db_statement_timeout_ms: int = Field(default=5000, ge=100)
    db_persistence_deadline_seconds: float = Field(default=3.0, gt=0)

    # Embeddings — fixed per database; changed only via explicit migrations.
    embedding_dim: int = Field(default=1024, ge=64, le=65536)
    ollama_embedding_model: str = "nomic-embed-text"
    memory_dedup_threshold: float = Field(default=0.92, ge=0.0, le=1.0)

    # Backup (foundation)
    backup_dir: Path = PROJECT_ROOT / "database" / "backups"
    backup_retention: int = Field(default=14, ge=1)

    # AI provider endpoints (Phase 2 clients; endpoints recorded now)
    ollama_host: str = "http://localhost:11434"
    ollama_model: str = "qwen3:8b"
    ollama_keep_alive: str = "10m"  # keep model warm between requests
    # Disable reasoning ("think") channel for thinking models like qwen3.
    # Reasoning otherwise consumes the token budget before any answer text.
    ollama_think: bool = False
    ollama_chat_read_timeout_seconds: float = Field(default=90.0, gt=1.0)
    ollama_cold_load_timeout_seconds: float = Field(default=180.0, gt=1.0)
    ollama_ps_timeout_seconds: float = Field(default=15.0, gt=0.5)
    # ResourceOrchestrator budgets & thresholds (v2 Phase 1 Step 4)
    resource_ram_reserve_mb: float = Field(default=1024.0, ge=0.0)
    resource_vram_reserve_mb: float = Field(default=384.0, ge=0.0)
    resource_elevated_pressure_pct: float = Field(default=75.0, ge=10.0, le=99.0)
    resource_high_pressure_pct: float = Field(default=88.0, ge=10.0, le=99.0)
    resource_critical_pressure_pct: float = Field(default=95.0, ge=10.0, le=100.0)
    resource_ollama_unload_timeout_seconds: float = Field(default=30.0, gt=0.1)
    ollama_unload_poll_initial_seconds: float = Field(default=0.05, gt=0.005)
    ollama_unload_poll_max_seconds: float = Field(default=1.0, gt=0.01)
    resource_monitor_min_interval_seconds: float = Field(default=1.0, ge=0.0)
    groq_model: str = "llama-3.3-70b-versatile"
    groq_api_base: str = "https://api.groq.com/openai/v1"
    gemini_model: str = "gemini-2.5-flash"
    gemini_api_base: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    openrouter_model: str = "openrouter/free"
    openrouter_api_base: str = "https://openrouter.ai/api/v1"
    mistral_model: str = "mistral-small-latest"
    mistral_api_base: str = "https://api.mistral.ai/v1"
    cloud_capability_pools: dict[str, tuple[str, ...]] = Field(
        default_factory=lambda: {
            "fast": ("groq", "gemini"),
            "reasoning": ("gemini", "groq"),
            "long_context": ("gemini", "openrouter"),
            "general": ("groq", "mistral", "openrouter"),
            "private": (),
            "tool_loop": (),
        }
    )
    cloud_fallback_enabled: bool = True
    cloud_degraded_latency_ms: float = Field(default=2500.0, gt=0)
    cloud_degraded_error_threshold: int = Field(default=2, ge=1, le=20)
    cloud_default_cooldown_seconds: float = Field(default=60.0, ge=1.0, le=3600.0)
    cloud_daily_quota_cooldown_seconds: float = Field(
        default=3600.0, ge=60.0, le=86400.0
    )

    # Security
    approval_timeout_seconds: float = Field(default=30.0, gt=0)
    audit_log_name: str = "audit.log"
    filesystem_allowed_roots: tuple[Path, ...] = ()

    # Routing (Stage 2.4) — local-first, bounded retries, consent timeout
    routing_max_retries: int = Field(default=2, ge=0, le=5)
    routing_budget_seconds: float = Field(default=120.0, gt=0)
    routing_backoff_base_seconds: float = Field(default=0.5, gt=0)
    routing_backoff_max_seconds: float = Field(default=8.0, gt=0)
    cloud_consent_timeout_seconds: float = Field(default=30.0, gt=0)
    health_hard_down_ttl_seconds: float = Field(default=5.0, gt=0)

    # Chat orchestration (Stage 2.5)
    chat_max_concurrent_generations: int = Field(default=1, ge=1, le=16)
    chat_concurrency_policy: Literal["reject", "queue"] = "reject"
    chat_completed_cache_size: int = Field(default=64, ge=1, le=1024)

    # Bounded local tool orchestration (Phase 9.3)
    tool_loop_max_rounds: int = Field(default=4, ge=1, le=12)
    tool_loop_max_calls_per_turn: int = Field(default=6, ge=1, le=20)
    tool_loop_max_duration_seconds: float = Field(default=60.0, gt=0, le=300.0)
    tool_loop_max_single_output_bytes: int = Field(default=16_384, ge=256, le=262_144)
    tool_loop_max_cumulative_output_bytes: int = Field(
        default=32_768, ge=512, le=524_288
    )
    tool_loop_max_argument_bytes: int = Field(default=8_192, ge=128, le=65_536)
    tool_loop_max_model_retries: int = Field(default=1, ge=0, le=3)
    tool_loop_max_consecutive_failures: int = Field(default=2, ge=1, le=5)
    tool_loop_max_response_bytes: int = Field(default=32_768, ge=512, le=262_144)

    # Web search & fetch (v2 Phase 1 Step 6)
    web_search_provider: Literal["duckduckgo", "searxng"] = "duckduckgo"
    web_searxng_url: str = ""
    web_search_timeout_seconds: float = Field(default=10.0, gt=0, le=60.0)
    web_fetch_timeout_seconds: float = Field(default=10.0, gt=0, le=60.0)
    web_search_max_results: int = Field(default=5, ge=1, le=20)
    web_fetch_max_bytes: int = Field(default=1_048_576, ge=1024, le=10_485_760)
    web_fetch_max_text_chars: int = Field(default=20_000, ge=256, le=200_000)

    # Voice TTS & optional Kokoro (v2 Phase 1 Step 7)
    tts_provider: Literal["piper", "kokoro"] = "piper"
    tts_piper_model_path: str = ""
    kokoro_enabled: bool = False
    kokoro_model_path: str = ""
    kokoro_voices_path: str = ""
    kokoro_voice: str = "af_heart"
    tts_chunk_bytes: int = Field(default=8192, ge=1024, le=131_072)
    tts_max_queue_utterances: int = Field(default=16, ge=1, le=64)
    tts_max_queue_chunks: int = Field(default=8, ge=1, le=64)
    tts_max_buffered_bytes: int = Field(default=524_288, ge=16_384, le=8_388_608)
    tts_timeout_seconds: float = Field(default=20.0, gt=0, le=120.0)
    tts_playback_timeout_seconds: float = Field(default=10.0, gt=0, le=60.0)

    # UI
    hotkey_quit: str = "Ctrl+Alt+Q"

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        upper = value.upper()
        if upper not in allowed:
            raise ValueError(f"log_level must be one of {allowed}")
        return upper

    @field_validator("cloud_capability_pools")
    @classmethod
    def _validate_cloud_capability_pools(
        cls, value: dict[str, tuple[str, ...] | list[str]]
    ) -> dict[str, tuple[str, ...]]:
        defaults: dict[str, tuple[str, ...]] = {
            "fast": ("groq", "gemini"),
            "reasoning": ("gemini", "groq"),
            "long_context": ("gemini", "openrouter"),
            "general": ("groq", "mistral", "openrouter"),
            "private": (),
            "tool_loop": (),
        }
        allowed_cloud = {"groq", "gemini", "openrouter", "mistral"}
        local_only = {"private", "tool_loop"}
        if not isinstance(value, dict):
            raise ValueError("cloud_capability_pools must be a mapping")
        merged = dict(defaults)
        for raw_cap, raw_pool in value.items():
            cap = str(raw_cap).strip().lower()
            if cap not in defaults:
                raise ValueError(f"unknown task capability: {raw_cap!r}")
            if not isinstance(raw_pool, (tuple, list)):
                raise ValueError(f"pool for {cap!r} must be a tuple or list")
            cleaned: list[str] = []
            seen: set[str] = set()
            for raw_pid in raw_pool:
                pid = str(raw_pid).strip().lower()
                if pid in ("ollama", "local"):
                    raise ValueError(
                        f"local provider {pid!r} cannot be configured in cloud pool {cap!r}"
                    )
                if pid not in allowed_cloud:
                    raise ValueError(f"unknown cloud provider {pid!r} in pool {cap!r}")
                if pid in seen:
                    raise ValueError(
                        f"duplicate provider {pid!r} in cloud pool {cap!r}"
                    )
                seen.add(pid)
                cleaned.append(pid)
            if cap in local_only and cleaned:
                raise ValueError(
                    f"local-only capability {cap!r} cannot have cloud providers"
                )
            merged[cap] = tuple(cleaned)
        return merged

    @property
    def is_production(self) -> bool:
        return self.environment is Environment.PRODUCTION

    @property
    def audit_log_path(self) -> Path:
        return self.log_dir / self.audit_log_name


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached application settings singleton."""
    return Settings()
