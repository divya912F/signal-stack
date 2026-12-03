"""Runtime configuration, read from environment variables (and an optional .env file)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:  # python-dotenv is optional
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # pragma: no cover
    pass


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DATA_DIR", "data")))
    db_path: Path = field(default_factory=lambda: Path(os.getenv("DB_PATH", "")) if os.getenv("DB_PATH") else Path(os.getenv("DATA_DIR", "data")) / "signalstack.db")
    secret_key: str = field(default_factory=lambda: os.getenv("SECRET_KEY", "dev-change-me"))

    # LLM: comma separated provider order. Supported: gemini, groq, openrouter, ollama, cerebras, openai_compat
    llm_providers: list[str] = field(default_factory=lambda: [p.strip() for p in os.getenv("LLM_PROVIDERS", "gemini,groq").split(",") if p.strip()])
    gemini_api_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", ""))
    gemini_model_smart: str = field(default_factory=lambda: os.getenv("GEMINI_MODEL_SMART", "gemini-3.8-flash"))
    gemini_model_fast: str = field(default_factory=lambda: os.getenv("GEMINI_MODEL_FAST", "gemini-3.5-flash-lite"))
    groq_api_key: str = field(default_factory=lambda: os.getenv("GROQ_API_KEY", ""))
    groq_model_smart: str = field(default_factory=lambda: os.getenv("GROQ_MODEL_SMART", "openai/gpt-oss-120b"))
    groq_model_fast: str = field(default_factory=lambda: os.getenv("GROQ_MODEL_FAST", "openai/gpt-oss-20b"))
    openrouter_api_key: str = field(default_factory=lambda: os.getenv("OPENROUTER_API_KEY", ""))
    openrouter_model_smart: str = field(default_factory=lambda: os.getenv("OPENROUTER_MODEL_SMART", "meta-llama/llama-3.3-70b-instruct:free"))
    openrouter_model_fast: str = field(default_factory=lambda: os.getenv("OPENROUTER_MODEL_FAST", "meta-llama/llama-3.3-70b-instruct:free"))
    cerebras_api_key: str = field(default_factory=lambda: os.getenv("CEREBRAS_API_KEY", ""))
    cerebras_model_smart: str = field(default_factory=lambda: os.getenv("CEREBRAS_MODEL_SMART", "llama-3.3-70b"))
    cerebras_model_fast: str = field(default_factory=lambda: os.getenv("CEREBRAS_MODEL_FAST", "llama3.1-8b"))
    ollama_url: str = field(default_factory=lambda: os.getenv("OLLAMA_URL", "http://localhost:11434"))
    ollama_model_smart: str = field(default_factory=lambda: os.getenv("OLLAMA_MODEL_SMART", "llama3.1:8b"))
    ollama_model_fast: str = field(default_factory=lambda: os.getenv("OLLAMA_MODEL_FAST", "llama3.1:8b"))
    llm_min_interval: float = field(default_factory=lambda: _float("LLM_MIN_INTERVAL_SECONDS", 6.0))
    llm_timeout: int = field(default_factory=lambda: _int("LLM_TIMEOUT_SECONDS", 180))
    llm_cache: bool = field(default_factory=lambda: _bool("LLM_CACHE", True))

    # Search (all optional; at least one web search provider is recommended)
    brave_api_key: str = field(default_factory=lambda: os.getenv("BRAVE_API_KEY", ""))
    searxng_url: str = field(default_factory=lambda: os.getenv("SEARXNG_URL", ""))
    use_ddgs: bool = field(default_factory=lambda: _bool("USE_DDGS", True))
    reddit_client_id: str = field(default_factory=lambda: os.getenv("REDDIT_CLIENT_ID", ""))
    reddit_client_secret: str = field(default_factory=lambda: os.getenv("REDDIT_CLIENT_SECRET", ""))
    news_hl: str = field(default_factory=lambda: os.getenv("NEWS_LANGUAGE", "en"))

    # Crawling
    user_agent: str = field(default_factory=lambda: os.getenv("CRAWLER_USER_AGENT", "SignalStackBot/1.0 (+https://github.com/your-org/signal-stack; research crawler)"))
    per_host_delay: float = field(default_factory=lambda: _float("CRAWL_PER_HOST_DELAY_SECONDS", 2.0))
    http_timeout: int = field(default_factory=lambda: _int("HTTP_TIMEOUT_SECONDS", 20))
    max_page_bytes: int = field(default_factory=lambda: _int("MAX_PAGE_BYTES", 3_000_000))
    initial_lookback_days: int = field(default_factory=lambda: _int("INITIAL_LOOKBACK_DAYS", 30))
    render_js: str = field(default_factory=lambda: os.getenv("RENDER_JS", "auto"))   # auto | 0
    crawl_workers: int = field(default_factory=lambda: _int("CRAWL_WORKERS", 6))
    max_items_per_source: int = field(default_factory=lambda: _int("MAX_ITEMS_PER_SOURCE", 25))
    max_triage_records: int = field(default_factory=lambda: _int("MAX_TRIAGE_RECORDS", 300))
    max_deep_analysis: int = field(default_factory=lambda: _int("MAX_DEEP_ANALYSIS", 36))

    # Scheduler
    scheduler_enabled: bool = field(default_factory=lambda: _bool("SCHEDULER_ENABLED", True))
    scheduler_tick_seconds: int = field(default_factory=lambda: _int("SCHEDULER_TICK_SECONDS", 30))
    cron_secret: str = field(default_factory=lambda: os.getenv("CRON_SECRET", ""))

    # Optional e-mail delivery (e.g. Gmail SMTP with an app password, free)
    smtp_host: str = field(default_factory=lambda: os.getenv("SMTP_HOST", ""))
    smtp_port: int = field(default_factory=lambda: _int("SMTP_PORT", 587))
    smtp_user: str = field(default_factory=lambda: os.getenv("SMTP_USER", ""))
    smtp_password: str = field(default_factory=lambda: os.getenv("SMTP_PASSWORD", ""))
    smtp_from: str = field(default_factory=lambda: os.getenv("SMTP_FROM", ""))

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "uploads").mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)


settings = Settings()


def reload_settings() -> Settings:
    """Re-read the environment (used by tests)."""
    global settings
    new = Settings()
    settings.__dict__.update(new.__dict__)
    return settings
