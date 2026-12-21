"""Safety guardrails for OpsPilot workflow-gap simulation harnesses.

HARD SAFETY RULES:
1. Refuse to run unless KIPPS_MODE == 'mock'.
2. Refuse to run unless DATABASE_URL starts with 'sqlite'.
3. Default LLM_MODE == 'mock'; live LLM allowed only when --live-llm-cap > 0 (max 40).
4. Never print API keys, tokens, or real phone numbers (use +9199000000NN).
"""

from __future__ import annotations

import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings
from app.db.models import Base
from app.db.session import init_db

MAX_LIVE_LLM_CAP = 40
_SECRET_PATTERNS = (
    re.compile(r"(AIza[0-9A-Za-z_\-]{20,})"),
    re.compile(r"(sk-[0-9A-Za-z_\-]{20,})"),
    re.compile(r"(gsk_[0-9A-Za-z_\-]{20,})"),
)


def assert_safe_mode(
    kipps_mode: str,
    database_url: str,
    llm_mode: str = "mock",
    live_llm_cap: int = 0,
) -> None:
    """Abort immediately if any hard safety rule would be violated."""
    if (kipps_mode or "").strip().lower() != "mock":
        raise RuntimeError(
            f"SAFETY ABORT: KIPPS_MODE must be 'mock', got {kipps_mode!r}"
        )
    if not (database_url or "").strip().lower().startswith("sqlite"):
        raise RuntimeError(
            f"SAFETY ABORT: DATABASE_URL must start with 'sqlite', got scheme "
            f"{(database_url or '').split(':', 1)[0]!r}"
        )
    if live_llm_cap < 0 or live_llm_cap > MAX_LIVE_LLM_CAP:
        raise RuntimeError(
            f"SAFETY ABORT: --live-llm-cap must be in 0..{MAX_LIVE_LLM_CAP}, got {live_llm_cap}"
        )
    if (llm_mode or "").strip().lower() != "mock" and live_llm_cap <= 0:
        raise RuntimeError(
            "SAFETY ABORT: LLM_MODE must be 'mock' unless --live-llm-cap N (1..40) is set"
        )


def enforce_safe_env() -> None:
    """Pin environment variables to mock + sqlite BEFORE importing app internals."""
    os.environ["KIPPS_MODE"] = "mock"
    os.environ["LLM_MODE"] = "mock"
    os.environ["DATABASE_URL"] = "sqlite:///:memory:"
    os.environ["OPSPILOT_API_KEY"] = ""
    os.environ["OWNER_PHONE"] = "+919900000099"
    os.environ["CATALOG_SHEET_CSV_URL"] = ""
    os.environ["PUBLIC_BASE_URL"] = ""
    os.environ["KIPPS_VOICE_ENABLED"] = "false"
    get_settings.cache_clear()


def make_safe_settings(db_url: str) -> Settings:
    """Return an isolated mock Settings instance validated by assert_safe_mode."""
    settings = Settings(
        _env_file=None,
        APP_ENV="test",
        DATABASE_URL=db_url,
        KIPPS_MODE="mock",
        LLM_MODE="mock",
        OPSPILOT_API_KEY="",
        OWNER_PHONE="+919900000099",
        PUBLIC_BASE_URL="",
        CATALOG_SHEET_CSV_URL="",
        KIPPS_VOICE_ENABLED=False,
        KIPPS_API_KEY="",
        KIPPS_CRM_SYNC_WEBHOOK_URL="",
        KIPPS_FOLLOWUP_WEBHOOK_URL="",
        KIPPS_VOICE_WEBHOOK_URL="",
        KIPPS_HANDOFF_WEBHOOK_URL="",
        KIPPS_HANDOFF_CAMPAIGN_WEBHOOK_URL="",
        GEMINI_API_KEY="",
        GEMINI_API_KEYS="",
        OPENAI_API_KEY="",
        OPENAI_API_KEYS="",
        GROQ_API_KEY="",
        GROQ_API_KEYS="",
        SILENT_AFTER_DELIVERY_HOURS=4,
    )
    assert_safe_mode(settings.KIPPS_MODE, settings.DATABASE_URL, settings.LLM_MODE, 0)
    return settings


def fake_phone(index: int) -> str:
    """Return deterministic synthetic phone numbers (+91990000XXXX)."""
    return f"+919900{index:06d}"


def sanitize_text(text: str) -> str:
    """Redact any accidental API-key-like strings from reports or logs."""
    out = str(text or "")
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


@contextmanager
def temp_sqlite_session() -> Iterator[tuple[Session, Settings, str]]:
    """Yield an isolated SQLite DB session backed by a temporary file (cleaned up on exit)."""
    with tempfile.TemporaryDirectory(prefix="opspilot_sim_") as tmpdir:
        db_path = Path(tmpdir) / "sim.db"
        db_url = f"sqlite:///{db_path.as_posix()}"
        settings = make_safe_settings(db_url)
        engine = create_engine(db_url, connect_args={"check_same_thread": False})
        try:
            init_db(engine)
            SessionMaker = sessionmaker(
                bind=engine, autocommit=False, autoflush=False, expire_on_commit=False
            )
            db = SessionMaker()
            try:
                yield db, settings, db_url
            finally:
                db.close()
        finally:
            engine.dispose()


def create_memory_session() -> tuple[Session, Settings, object]:
    """Create a fast in-memory SQLite session (caller must close session & dispose engine)."""
    db_url = "sqlite:///:memory:"
    settings = make_safe_settings(db_url)
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    init_db(engine)
    SessionMaker = sessionmaker(
        bind=engine, autocommit=False, autoflush=False, expire_on_commit=False
    )
    return SessionMaker(), settings, engine
