"""Stage 3 foundation acceptance tests for OpsPilot Phase 1."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from fastapi.testclient import TestClient
import httpx
import pytest
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings, load_business_config
from app.db.models import Appointment, ContactMirror, KippsUsageLog, Quotation
import app.db.session as db_session_module
from app.db.session import get_engine, init_db, normalize_phone, rewrite_database_url
from app.integrations.kipps_client import (
    CreditLimitExceededError,
    LiveKippsClient,
    MockKippsClient,
    get_kipps_client,
)
import app.main as main_module
from app.models.schemas import (
    ConversationSummary,
    Intent,
    KippsContact,
    LeadStage,
    Priority,
    QualificationResult,
)
from app.services.business_actions import BusinessActionsService
from app.services.llm_client import LLMClient


@pytest.fixture()
def db_session(tmp_path):
    """Provide an isolated SQLite Session bound to pytest tmp_path."""
    db_file = tmp_path / "test_opspilot.db"
    engine = get_engine(f"sqlite:///{db_file}")
    init_db(target_engine=engine)
    TestingSessionLocal = sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# 1. Phone Normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_phone", "expected"),
    [
        ("9876543210", "+919876543210"),
        ("09876543210", "+919876543210"),
        ("919876543210", "+919876543210"),
        ("+91 98765-43210", "+919876543210"),
        ("(987) 654-3210", "+919876543210"),
        ("+1-415-555-0199", "+14155550199"),
    ],
)
def test_normalize_phone_valid(raw_phone: str, expected: str) -> None:
    assert normalize_phone(raw_phone) == expected


@pytest.mark.parametrize(
    "invalid_phone",
    [
        "",
        "   ",
        "12345",
        "abcdefghij",
        "+91-abc-12345",
        "9999999999999999",
    ],
)
def test_normalize_phone_invalid(invalid_phone: str) -> None:
    with pytest.raises(ValueError):
        normalize_phone(invalid_phone)


# ---------------------------------------------------------------------------
# 2. Database URL Rewrite & Engine Configuration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_url", "expected_url"),
    [
        ("postgres://user:pass@host:5432/dbname", "postgresql://user:pass@host:5432/dbname"),
        ("POSTGRES://user:pass@host:5432/dbname", "postgresql://user:pass@host:5432/dbname"),
        ("postgresql://user:pass@host:5432/dbname", "postgresql://user:pass@host:5432/dbname"),
        ("sqlite:///./test.db", "sqlite:///./test.db"),
    ],
)
def test_rewrite_database_url(raw_url: str, expected_url: str) -> None:
    assert rewrite_database_url(raw_url) == expected_url


def test_get_engine_check_same_thread_only_for_sqlite(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    captured_calls: list[tuple[str, dict[str, Any]]] = []
    real_create_engine = db_session_module.create_engine

    def spy_create_engine(url: str, **kwargs: Any):
        captured_calls.append((url, dict(kwargs)))
        if url.startswith("sqlite"):
            return real_create_engine(url, **kwargs)
        return SimpleNamespace(url=url, kwargs=kwargs)

    monkeypatch.setattr(db_session_module, "create_engine", spy_create_engine)

    sqlite_url = f"sqlite:///{tmp_path / 'check.db'}"
    sqlite_engine = get_engine(sqlite_url)
    sqlite_engine.dispose()

    get_engine("postgres://user:pass@localhost:5432/opspilot")

    assert captured_calls[0][0] == sqlite_url
    assert captured_calls[0][1]["connect_args"] == {"check_same_thread": False}

    assert captured_calls[1][0] == "postgresql://user:pass@localhost:5432/opspilot"
    assert captured_calls[1][1]["connect_args"] == {}


# ---------------------------------------------------------------------------
# 3. BusinessConfig Loading
# ---------------------------------------------------------------------------


def test_business_config_loads_expected_catalogue_orders_slots_and_thresholds() -> None:
    cfg = load_business_config()

    assert cfg.business_name == "Apex Furniture Studio"
    assert cfg.currency == "INR"
    assert cfg.max_auto_discount_pct == 10
    assert cfg.high_value_threshold_inr == 100000
    assert cfg.confidence_escalation_threshold == pytest.approx(0.70)
    assert cfg.supported_languages == ["en", "hi", "mr"]

    assert len(cfg.catalogue) == 6
    assert len(cfg.sample_orders) == 3
    assert len(cfg.appointment_slots) == 6


# ---------------------------------------------------------------------------
# 4. MockKippsClient
# ---------------------------------------------------------------------------


def test_mock_kipps_client_upsert_merge_stage_outbox_usage_and_verify(
    db_session: Session,
) -> None:
    settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        KIPPS_MODE="mock",
        KIPPS_VOICE_ENABLED=False,
    )
    client = get_kipps_client(db_session, settings=settings)
    assert isinstance(client, MockKippsClient)

    created = client.upsert_contact(
        KippsContact(
            phone="9876543210",
            name="Aarav Mehta",
            city="Pune",
            budget_inr=120000,
            tags=["inbound", "chairs"],
            custom_fields={"source": "whatsapp", "company": "Mehta Tech"},
        )
    )
    assert created.phone == "+919876543210"
    assert created.contact_id is not None
    original_id = created.contact_id

    # Partial upsert must not clobber existing name/budget_inr/contact_id
    updated = client.upsert_contact(
        KippsContact(
            phone="09876543210",
            city="Mumbai",
            tags=["chairs", "bulk"],
            custom_fields={"segment": "B2B"},
        )
    )
    assert updated.contact_id == original_id
    assert updated.name == "Aarav Mehta"
    assert updated.budget_inr == 120000
    assert updated.city == "Mumbai"
    assert updated.tags == ["inbound", "chairs", "bulk"]
    assert updated.custom_fields == {
        "source": "whatsapp",
        "company": "Mehta Tech",
        "segment": "B2B",
    }

    # Verify stage update, duplicate-free tag merge, non-destructive custom_fields merge
    staged = client.update_stage_and_tags(
        phone="+91 98765-43210",
        stage=LeadStage.QUOTATION_SENT,
        add_tags=["bulk", "quote_sent"],
        custom_fields={"quote_id": "QT-1234", "segment": "Enterprise"},
    )
    assert staged.stage == LeadStage.QUOTATION_SENT
    assert staged.tags == ["inbound", "chairs", "bulk", "quote_sent"]
    assert staged.custom_fields == {
        "source": "whatsapp",
        "company": "Mehta Tech",
        "segment": "Enterprise",
        "quote_id": "QT-1234",
    }

    fetched = client.get_contact_by_phone("919876543210")
    assert fetched is not None
    assert fetched.contact_id == original_id
    assert fetched.stage == LeadStage.QUOTATION_SENT

    mirror_row = db_session.get(ContactMirror, "+919876543210")
    assert mirror_row is not None
    assert mirror_row.kipps_contact_id == original_id

    # Outbox entries for WhatsApp, Voice, Human Handoff
    wa_res = client.send_whatsapp_message("9876543210", "Your quote is ready.")
    voice_res = client.trigger_voice_call("9876543210", {"topic": "quote_follow_up"})
    handoff_res = client.handoff_to_human(
        "9876543210",
        ConversationSummary(
            intent=Intent.BULK_PURCHASE,
            budget_inr=120000,
            products=["Apex ErgoPro Mesh Office Chair"],
            actions_taken=["quotation_sent"],
            lead_score=85,
            next_best_action="owner_call",
            current_stage=LeadStage.NEGOTIATION,
            sentiment="positive",
            owner_brief="High-value bulk chair enquiry.",
        ),
    )

    assert len(client.outbox) == 3
    assert [item["channel"] for item in client.outbox] == [
        "whatsapp",
        "voice",
        "human_handoff",
    ]
    assert wa_res["status"] == "mock_sent"
    assert voice_res["status"] == "mock_triggered"
    assert handoff_res["status"] == "mock_handed_off"

    # verify_credentials consumes 0 credits and writes no usage log
    usage_before_verify = db_session.scalar(select(func.count(KippsUsageLog.id)))
    cred_res = client.verify_credentials()
    usage_after_verify = db_session.scalar(select(func.count(KippsUsageLog.id)))

    assert cred_res == {"status": "ok", "mode": "mock", "credits_consumed": 0}
    assert usage_after_verify == usage_before_verify

    usage_rows = db_session.scalars(select(KippsUsageLog)).all()
    assert len(usage_rows) == 7
    assert all(row.mode == "mock" for row in usage_rows)


# ---------------------------------------------------------------------------
# 5. CreditLimitExceededError & LiveKippsClient Guardrails
# ---------------------------------------------------------------------------


def test_live_kipps_client_credit_cap_voice_flag_and_verify_credentials(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    cap = 3
    now_utc = datetime.now(timezone.utc)
    yesterday_utc = now_utc - timedelta(days=1)

    # Seed yesterday's live logs and today's mock logs (neither should count toward today's cap)
    db_session.add(
        KippsUsageLog(
            mode="live",
            action="send_whatsapp_message",
            phone="+919876543210",
            created_at=yesterday_utc,
        )
    )
    db_session.add(
        KippsUsageLog(
            mode="mock",
            action="send_whatsapp_message",
            phone="+919876543210",
            created_at=now_utc,
        )
    )
    db_session.commit()

    settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        KIPPS_MODE="live",
        KIPPS_API_BASE_URL="https://backend.kipps.ai",
        KIPPS_API_KEY="test-kipps-secret-key",
        KIPPS_VOICE_ENABLED=False,
        KIPPS_MAX_DAILY_LIVE_CALLS=cap,
    )
    client = get_kipps_client(db_session, settings=settings)
    assert isinstance(client, LiveKippsClient)

    # Below cap: voice disabled raises RuntimeError; other actions hit Phase 2 NotImplementedError
    with pytest.raises(RuntimeError, match="KIPPS_VOICE_ENABLED=false"):
        client.trigger_voice_call("9876543210", {"topic": "follow_up"})

    with pytest.raises(NotImplementedError):
        client.send_whatsapp_message("9876543210", "Hello")

    # Seed `cap` live rows for current UTC day
    for i in range(cap):
        db_session.add(
            KippsUsageLog(
                mode="live",
                action=f"action_{i}",
                phone="+919876543210",
                created_at=now_utc,
            )
        )
    db_session.commit()

    with pytest.raises(CreditLimitExceededError):
        client.send_whatsapp_message("9876543210", "Blocked")

    with pytest.raises(CreditLimitExceededError):
        client.trigger_voice_call("9876543210", {"topic": "blocked"})

    # verify_credentials must NOT be blocked by daily credit cap and must call /tenant/organizations/
    captured_req: dict[str, Any] = {}

    def fake_httpx_get(url: str, headers: dict[str, str], timeout: float):
        captured_req["url"] = url
        captured_req["headers"] = headers
        captured_req["timeout"] = timeout
        return httpx.Response(
            status_code=200,
            json=[
                {
                    "id": "org-uuid-1",
                    "name": "Apex Studio",
                    "available_credits": "1000",
                    "can_use_own_api_key": True,
                    "whatsapp_integration_allowed": "true",
                    "plan_name": "Pro",
                }
            ],
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(httpx, "get", fake_httpx_get)
    verify_res = client.verify_credentials()

    assert captured_req["url"] == "https://backend.kipps.ai/tenant/organizations/"
    assert captured_req["headers"]["Authorization"] == "Api-Key test-kipps-secret-key"
    assert verify_res == {
        "valid": True,
        "organization_id": "org-uuid-1",
        "organization_name": "Apex Studio",
        "available_credits": "1000",
        "can_use_own_api_key": True,
        "whatsapp_integration_allowed": "true",
        "plan_name": "Pro",
    }


# ---------------------------------------------------------------------------
# 6. BusinessActionsService
# ---------------------------------------------------------------------------


def test_business_actions_generate_quotation_decimal_math_and_persistence(
    db_session: Session,
) -> None:
    service = BusinessActionsService(db_session)

    # Standard quotation: AFS-CHR-001 (12500 x 2 = 25000.00, 0% discount, 18% GST = 4500.00)
    std_quote = service.generate_quotation("9876543210", "AFS-CHR-001", quantity=2)
    assert std_quote["phone"] == "+919876543210"
    assert std_quote["subtotal_inr"] == Decimal("25000.00")
    assert std_quote["discount_pct"] == Decimal("0.00")
    assert std_quote["discount_inr"] == Decimal("0.00")
    assert std_quote["taxable_inr"] == Decimal("25000.00")
    assert std_quote["gst_inr"] == Decimal("4500.00")
    assert std_quote["total_inr"] == Decimal("29500.00")
    assert std_quote["requires_approval"] is False
    assert std_quote["status"] == "ISSUED"

    # Bulk auto-discount: AFS-CHR-001 (bulk_min_qty=10, bulk_discount_pct=8)
    bulk_quote = service.generate_quotation("9876543210", "afs-chr-001", quantity=10)
    assert bulk_quote["subtotal_inr"] == Decimal("125000.00")
    assert bulk_quote["discount_pct"] == Decimal("8.00")
    assert bulk_quote["discount_inr"] == Decimal("10000.00")
    assert bulk_quote["taxable_inr"] == Decimal("115000.00")
    assert bulk_quote["gst_inr"] == Decimal("20700.00")
    assert bulk_quote["total_inr"] == Decimal("135700.00")
    assert bulk_quote["requires_approval"] is False
    assert bulk_quote["status"] == "ISSUED"

    # High discount (> 10%): AFS-CAB-006 (18500 x 1, 15% discount -> 2775.00 off, taxable 15725.00, GST 2830.50)
    approval_quote = service.generate_quotation(
        "09876543210", "AFS-CAB-006", quantity=1, requested_discount_pct=15.0
    )
    assert approval_quote["subtotal_inr"] == Decimal("18500.00")
    assert approval_quote["discount_pct"] == Decimal("15.00")
    assert approval_quote["discount_inr"] == Decimal("2775.00")
    assert approval_quote["taxable_inr"] == Decimal("15725.00")
    assert approval_quote["gst_inr"] == Decimal("2830.50")
    assert approval_quote["total_inr"] == Decimal("18555.50")
    assert approval_quote["requires_approval"] is True
    assert approval_quote["status"] == "PENDING_APPROVAL"

    persisted = db_session.get(Quotation, approval_quote["quote_id"])
    assert persisted is not None
    assert persisted.phone == "+919876543210"
    assert persisted.total_inr == Decimal("18555.50")
    assert persisted.status == "PENDING_APPROVAL"


def test_business_actions_inventory_appointment_order_and_payment_link(
    db_session: Session,
) -> None:
    service = BusinessActionsService(db_session)

    # lookup_inventory
    all_items = service.lookup_inventory("")
    assert len(all_items) == 6
    chair_matches = service.lookup_inventory("chair")
    assert len(chair_matches) == 1
    assert chair_matches[0]["sku"] == "AFS-CHR-001"
    assert chair_matches[0]["in_stock"] is True
    assert service.lookup_inventory("nonexistent-xyz") == []

    # book_appointment
    valid_slot = service.config.appointment_slots[0]
    apt = service.book_appointment("9876543210", valid_slot, "Showroom ergonomic chair trial")
    assert apt["phone"] == "+919876543210"
    assert apt["status"] == "CONFIRMED"
    assert apt["slot_verified"] is True

    apt_row = db_session.get(Appointment, apt["appointment_id"])
    assert apt_row is not None
    assert apt_row.slot == valid_slot

    custom_apt = service.book_appointment("9876543210", "2026-12-20 12:00 IST", "Custom visit")
    assert custom_apt["slot_verified"] is False

    # lookup_order
    order_res = service.lookup_order("9823011223", "AFS-ORD-1001")
    assert order_res["found"] is True
    assert order_res["order"]["status"] == "DISPATCHED"
    assert len(order_res["orders"]) == 1

    missing_order = service.lookup_order("9876543210", "AFS-ORD-9999")
    assert missing_order["found"] is False
    assert missing_order["order"] is None
    assert missing_order["orders"] == []

    # generate_payment_link (deterministic)
    link_1 = service.generate_payment_link("9876543210", 29500, "QT-1001")
    link_2 = service.generate_payment_link("+91 98765-43210", 29500, "QT-1001")
    link_diff = service.generate_payment_link("9876543210", 29501, "QT-1001")

    assert link_1["payment_url"] == link_2["payment_url"]
    assert link_1["upi_uri"] == link_2["upi_uri"]
    assert link_1["payment_url"] != link_diff["payment_url"]
    assert "amt=29500" in link_1["payment_url"]
    assert link_1["currency"] == "INR"


# ---------------------------------------------------------------------------
# 7. LLMClient (Mock Mode, Failover, JSON Retry)
# ---------------------------------------------------------------------------


class _CustomTone(str, Enum):
    FORMAL = "formal"
    FRIENDLY = "friendly"


class _CustomChild(BaseModel):
    sku: str
    qty: int = Field(ge=1, le=50)


class _CustomPlan(BaseModel):
    title: str = Field(min_length=3)
    tone: _CustomTone
    confidence: float = Field(ge=0.1, le=0.9)
    tags: list[str]
    item: _CustomChild


def test_llm_client_mock_mode() -> None:
    settings = Settings(DATABASE_URL="sqlite:///:memory:", LLM_MODE="mock")
    client = LLMClient(settings=settings)

    text_out = client.complete_text("You are OpsPilot.", "Need 15 office chairs.")
    assert client.last_model_used == "mock"
    assert isinstance(text_out, str) and len(text_out) > 0

    qual = client.complete_json(
        "Qualify lead.",
        "Urgent bulk requirement for 20 office chairs, please escalate to manager.",
        QualificationResult,
    )
    assert isinstance(qual, QualificationResult)
    assert qual.intent == Intent.BULK_PURCHASE
    assert qual.priority == Priority.HIGH
    assert qual.needs_escalation is True
    assert client.last_model_used == "mock"

    summary = client.complete_json(
        "Summarize.",
        "Customer asked about order status.",
        ConversationSummary,
    )
    assert isinstance(summary, ConversationSummary)
    assert summary.intent == Intent.ORDER_STATUS

    custom = client.complete_json("Build plan.", "Create plan.", _CustomPlan)
    assert isinstance(custom, _CustomPlan)
    assert len(custom.title) >= 3
    assert 0.1 <= custom.confidence <= 0.9
    assert 1 <= custom.item.qty <= 50


def test_llm_client_live_failover_and_json_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        LLM_MODE="live",
        LLM_MODELS="gemini/gemini-2.5-flash,openai/gpt-4o-mini",
    )
    client = LLMClient(settings=settings)

    # 1) Provider exception on first model -> failover to second model for complete_text
    calls: list[str] = []

    def fake_completion_failover(model: str, messages: list[dict[str, str]], **kwargs: Any):
        calls.append(model)
        if model == "gemini/gemini-2.5-flash":
            raise RuntimeError("429 rate limit")
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Fallback reply OK"))]
        )

    monkeypatch.setattr("litellm.completion", fake_completion_failover)
    reply = client.complete_text("System", "Hello")
    assert reply == "Fallback reply OK"
    assert calls == ["gemini/gemini-2.5-flash", "openai/gpt-4o-mini"]
    assert client.last_model_used == "openai/gpt-4o-mini"

    # 2) First model fails provider call, second model returns invalid JSON on attempt 1 then valid fenced JSON on retry
    json_calls: list[tuple[str, int]] = []

    def fake_completion_retry(model: str, messages: list[dict[str, str]], **kwargs: Any):
        json_calls.append((model, len(messages)))
        if model == "gemini/gemini-2.5-flash":
            raise TimeoutError("Upstream timeout")
        if len(messages) == 2:
            return {"choices": [{"message": {"content": "not valid json"}}]}
        valid_payload = QualificationResult(
            language="en",
            intent=Intent.INVENTORY_ENQUIRY,
            priority=Priority.LOW,
            confidence=0.92,
            lead_score=72,
            next_best_action="share_stock",
        ).model_dump_json()
        return {
            "choices": [
                {"message": {"content": f"```json\n{valid_payload}\n```"}}
            ]
        }

    monkeypatch.setattr("litellm.completion", fake_completion_retry)
    parsed = client.complete_json("System", "Do you have standing desks?", QualificationResult)
    assert isinstance(parsed, QualificationResult)
    assert parsed.intent == Intent.INVENTORY_ENQUIRY
    assert parsed.confidence == pytest.approx(0.92)
    assert client.last_model_used == "openai/gpt-4o-mini"
    assert json_calls == [
        ("gemini/gemini-2.5-flash", 2),
        ("openai/gpt-4o-mini", 2),
        ("openai/gpt-4o-mini", 4),
    ]


# ---------------------------------------------------------------------------
# 8. FastAPI /health Endpoint
# ---------------------------------------------------------------------------


def test_health_endpoint_returns_expected_payload(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    health_engine = get_engine(f"sqlite:///{tmp_path / 'health.db'}")
    HealthSessionLocal = sessionmaker(
        bind=health_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )

    monkeypatch.setattr(db_session_module, "engine", health_engine)
    monkeypatch.setattr(db_session_module, "SessionLocal", HealthSessionLocal)
    monkeypatch.setattr(main_module, "init_db", lambda: init_db(target_engine=health_engine))

    get_settings.cache_clear()
    try:
        with TestClient(main_module.app) as test_client:
            response = test_client.get("/health")
    finally:
        get_settings.cache_clear()
        health_engine.dispose()

    assert response.status_code == 200
    payload = response.json()
    assert set(payload.keys()) == {
        "status",
        "business",
        "kipps_mode",
        "llm_mode",
        "voice_enabled",
    }
    assert payload["status"] == "ok"
    assert payload["business"] == "Apex Furniture Studio"
    assert payload["kipps_mode"] == "mock"
    assert payload["llm_mode"] == "mock"
    assert payload["voice_enabled"] is False
