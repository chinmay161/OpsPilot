"""Application settings and typed business configuration loader."""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
import hashlib
import hmac
from pathlib import Path
import re
from typing import Any, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables and `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_ENV: str = "development"
    DATABASE_URL: str = "sqlite:///./opspilot.db"
    KIPPS_MODE: Literal["mock", "live"] = "mock"
    KIPPS_API_BASE_URL: str = "https://backend.kipps.ai"
    KIPPS_API_KEY: str = ""
    KIPPS_CRM_SYNC_WEBHOOK_URL: str = ""
    KIPPS_FOLLOWUP_WEBHOOK_URL: str = ""
    KIPPS_VOICE_WEBHOOK_URL: str = ""
    KIPPS_HANDOFF_WEBHOOK_URL: str = ""
    KIPPS_HANDOFF_CAMPAIGN_WEBHOOK_URL: str = ""
    KIPPS_STATUS_CAMPAIGN_UUIDS: str = ""
    KIPPS_DEFAULT_ASSIGNEE_ID: str = ""
    KIPPS_VOICE_ENABLED: bool = False
    KIPPS_MAX_DAILY_LIVE_CALLS: int = 50
    OPSPILOT_API_KEY: str = ""
    PUBLIC_BASE_URL: str = ""
    OWNER_PHONE: str = ""
    CORS_ORIGINS: str = "*"
    LLM_MODE: Literal["mock", "live"] = "mock"
    LLM_MODELS: str = "gemini/gemini-2.5-flash,openai/gpt-4o-mini"
    GEMINI_API_KEY: str = ""
    GEMINI_API_KEYS: str = ""
    OPENAI_API_KEY: str = ""
    OPENAI_API_KEYS: str = ""
    GROQ_API_KEY: str = ""
    GROQ_API_KEYS: str = ""
    LLM_KEY_RETRIES: int = Field(default=0, ge=0)
    LLM_RETRY_DELAY_SECONDS: float = Field(default=0.25, ge=0.0)
    LLM_KEY_COOLDOWN_SECONDS: int = Field(default=60, ge=0)
    LLM_TIMEOUT_SECONDS: float = Field(default=4.0, ge=0.5)
    BUSINESS_CONFIG_PATH: str = "config/business_config.json"
    CATALOG_SHEET_CSV_URL: str = ""
    CATALOG_CACHE_TTL_SECONDS: int = Field(default=60, ge=0)
    SILENT_AFTER_DELIVERY_HOURS: int = Field(default=4, ge=1)

    @model_validator(mode="before")
    @classmethod
    def _accept_lowercase_llm_kwargs(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        aliases = (
            ("gemini_api_key", "GEMINI_API_KEY"),
            ("gemini_api_keys", "GEMINI_API_KEYS"),
            ("openai_api_key", "OPENAI_API_KEY"),
            ("openai_api_keys", "OPENAI_API_KEYS"),
            ("groq_api_key", "GROQ_API_KEY"),
            ("groq_api_keys", "GROQ_API_KEYS"),
            ("llm_key_retries", "LLM_KEY_RETRIES"),
            ("llm_retry_delay_seconds", "LLM_RETRY_DELAY_SECONDS"),
            ("llm_key_cooldown_seconds", "LLM_KEY_COOLDOWN_SECONDS"),
            ("llm_timeout_seconds", "LLM_TIMEOUT_SECONDS"),
        )
        for lower_k, upper_k in aliases:
            if lower_k in out and upper_k not in out:
                out[upper_k] = out[lower_k]
        return out

    @field_validator("KIPPS_MODE", "LLM_MODE", mode="before")
    @classmethod
    def _normalize_mode(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @property
    def gemini_api_key(self) -> str:
        return self.GEMINI_API_KEY

    @property
    def gemini_api_keys(self) -> str:
        return self.GEMINI_API_KEYS

    @property
    def openai_api_key(self) -> str:
        return self.OPENAI_API_KEY

    @property
    def openai_api_keys(self) -> str:
        return self.OPENAI_API_KEYS

    @property
    def groq_api_key(self) -> str:
        return self.GROQ_API_KEY

    @property
    def groq_api_keys(self) -> str:
        return self.GROQ_API_KEYS

    def get_provider_api_keys(self, provider: str) -> list[str]:
        """Return deduplicated, order-preserving API keys from plural pool and singular env vars."""
        norm = (provider or "").strip().lower()
        if norm in ("gemini", "google"):
            raw_pool, raw_single = self.GEMINI_API_KEYS, self.GEMINI_API_KEY
        elif norm == "groq":
            raw_pool, raw_single = self.GROQ_API_KEYS, self.GROQ_API_KEY
        elif norm == "openai":
            raw_pool, raw_single = self.OPENAI_API_KEYS, self.OPENAI_API_KEY
        else:
            return []

        candidates: list[str] = []
        if raw_pool:
            candidates.extend(
                part.strip() for part in re.split(r"[,\r\n]+", raw_pool) if part.strip()
            )
        if raw_single and raw_single.strip():
            candidates.append(raw_single.strip())

        return list(dict.fromkeys(candidates))

    @property
    def opspilot_api_key(self) -> str:
        return self.OPSPILOT_API_KEY.strip()

    @property
    def public_base_url(self) -> str:
        return self.PUBLIC_BASE_URL.strip().rstrip("/")

    @property
    def cors_origins_list(self) -> list[str]:
        origins = [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]
        return origins or ["*"]

    @property
    def llm_models_list(self) -> list[str]:
        return [m.strip() for m in self.LLM_MODELS.split(",") if m.strip()]

    @property
    def is_sqlite(self) -> bool:
        return self.DATABASE_URL.strip().lower().startswith("sqlite")


class CatalogueItem(BaseModel):
    """Single SKU entry in the business catalogue."""

    model_config = ConfigDict(extra="ignore")

    sku: str
    name: str
    category: str
    unit_price_inr: Decimal = Field(ge=0)
    stock_qty: int = Field(ge=0)
    bulk_min_qty: int = Field(ge=1)
    bulk_discount_pct: float = Field(ge=0.0, le=100.0)
    lead_time_days: int = Field(ge=0)
    aliases: list[str] = Field(default_factory=list)


class SampleOrder(BaseModel):
    """Seeded sample order entry for order status lookups."""

    model_config = ConfigDict(extra="ignore")

    order_id: str
    phone: str
    product: str
    status: str
    eta: str
    amount_inr: int
    payment_status: str


class BusinessConfig(BaseModel):
    """Industry-agnostic business configuration loaded from JSON."""

    model_config = ConfigDict(extra="ignore")

    business_name: str
    industry: str
    city: str
    currency: str = "INR"
    max_auto_discount_pct: float = 10.0
    high_value_threshold_inr: int = 100000
    confidence_escalation_threshold: float = 0.70
    supported_languages: list[str] = Field(default_factory=lambda: ["en", "hi", "mr"])
    catalogue: list[CatalogueItem]
    appointment_slots: list[str]
    sample_orders: list[SampleOrder]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application Settings."""
    return Settings()


def sign_quotation_token(quote_id: str, secret: str) -> str:
    """Return a short HMAC-SHA256 hex signature for a quotation PDF URL."""
    return hmac.new(
        secret.encode("utf-8"),
        quote_id.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:16]


def verify_quotation_token(quote_id: str, token: Optional[str], secret: str) -> bool:
    """Constant-time check for a quotation PDF query token."""
    provided = (token or "").strip()
    if not provided or not secret:
        return False
    expected = sign_quotation_token(quote_id, secret)
    return hmac.compare_digest(provided, expected)


def build_quotation_pdf_url(quote_id: str, settings: Optional[Settings] = None) -> str:
    """Build a relative or signed absolute public PDF URL for a quotation."""
    cfg = settings or get_settings()
    path = f"/api/v1/quotations/{quote_id}/pdf"
    base = cfg.public_base_url
    if not base:
        return path
    secret = cfg.opspilot_api_key
    if secret:
        token = sign_quotation_token(quote_id, secret)
        return f"{base}{path}?token={token}"
    return f"{base}{path}"


def load_business_config(
    config_path: Optional[Union[str, Path]] = None,
) -> BusinessConfig:
    """Load and validate BusinessConfig JSON from disk."""
    raw_path = Path(config_path) if config_path is not None else Path(get_settings().BUSINESS_CONFIG_PATH)
    resolved = raw_path
    if not resolved.is_absolute() and not resolved.exists():
        repo_root = Path(__file__).resolve().parents[2]
        candidate = repo_root / raw_path
        if candidate.exists():
            resolved = candidate
        elif config_path is None:
            resolved = repo_root / "config" / "business_config.json"

    content = resolved.read_text(encoding="utf-8")
    return BusinessConfig.model_validate_json(content)
