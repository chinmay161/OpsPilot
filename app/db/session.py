"""Database engine/session management and phone normalization utilities."""

from __future__ import annotations

import re
from collections.abc import Generator
from typing import Optional

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings

_STRIP_PHONE_CHARS_RE = re.compile(r"[\s\-().]+")


def normalize_phone(phone: str) -> str:
    """Normalize Indian and international phone numbers to E.164 format."""
    if not isinstance(phone, str):
        raise ValueError(f"Invalid phone number: {phone!r}")

    cleaned = _STRIP_PHONE_CHARS_RE.sub("", phone)
    has_plus = cleaned.startswith("+")
    digits = cleaned[1:] if has_plus else cleaned

    if not digits or not digits.isascii() or not digits.isdigit():
        raise ValueError(f"Invalid phone number: {phone!r}")

    if not has_plus:
        if len(digits) == 10:
            return f"+91{digits}"
        if len(digits) == 11 and digits.startswith("0"):
            return f"+91{digits[1:]}"
        if len(digits) == 12 and digits.startswith("91"):
            return f"+{digits}"
    else:
        if 11 <= len(digits) <= 15:
            return f"+{digits}"

    raise ValueError(f"Invalid phone number: {phone!r}")


def rewrite_database_url(database_url: str) -> str:
    """Rewrite leading postgres:// scheme to postgresql:// for Render/Neon compatibility."""
    url = database_url.strip()
    if url[:11].lower() == "postgres://":
        return "postgresql://" + url[11:]
    return url


def get_engine(database_url: Optional[str] = None) -> Engine:
    """Create a SQLAlchemy Engine with SQLite thread-safety args when appropriate."""
    url = rewrite_database_url(database_url or get_settings().DATABASE_URL)
    connect_args = {"check_same_thread": False} if url.lower().startswith("sqlite") else {}
    return create_engine(url, connect_args=connect_args, pool_pre_ping=True)


engine: Engine = get_engine()
SessionLocal = sessionmaker(
    bind=engine,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
)


def get_db() -> Generator[Session, None, None]:
    """Yield a SQLAlchemy Session and ensure it is always closed."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db(target_engine: Optional[Engine] = None) -> None:
    """Register ORM models, create tables, and apply safe additive column upgrades."""
    from app.db import models  # noqa: F401
    from app.db.models import Base

    bound_engine = target_engine or engine
    Base.metadata.create_all(bind=bound_engine)

    # Lightweight additive column check for existing SQLite/Postgres databases (e.g. opspilot.db)
    insp = inspect(bound_engine)
    if insp.has_table("follow_ups"):
        existing_cols = {col["name"] for col in insp.get_columns("follow_ups")}
        ts_type = (
            "TIMESTAMPTZ"
            if bound_engine.dialect.name == "postgresql"
            else "DATETIME"
        )
        with bound_engine.begin() as conn:
            if "requires_template" not in existing_cols:
                conn.execute(
                    text("ALTER TABLE follow_ups ADD COLUMN requires_template BOOLEAN NOT NULL DEFAULT FALSE")
                )
            if "template_name" not in existing_cols:
                conn.execute(
                    text("ALTER TABLE follow_ups ADD COLUMN template_name VARCHAR(128)")
                )
            if "delivery_status" not in existing_cols:
                conn.execute(
                    text("ALTER TABLE follow_ups ADD COLUMN delivery_status VARCHAR(32)")
                )
            if "delivered_at" not in existing_cols:
                conn.execute(
                    text(f"ALTER TABLE follow_ups ADD COLUMN delivered_at {ts_type}")
                )
            if "read_at" not in existing_cols:
                conn.execute(
                    text(f"ALTER TABLE follow_ups ADD COLUMN read_at {ts_type}")
                )
            if "replied_at" not in existing_cols:
                conn.execute(
                    text(f"ALTER TABLE follow_ups ADD COLUMN replied_at {ts_type}")
                )
