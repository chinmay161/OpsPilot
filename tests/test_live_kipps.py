"""Phase 4 tests: LiveKippsClient (httpx.MockTransport), single-sync optimization, API auth, and diagnostics."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings, get_settings
from app.db.models import KippsUsageLog
import app.db.session as db_session_module
from app.db.session import get_engine, init_db
from app.graph.workflow import run_opspilot_turn
from app.integrations.kipps_client import LiveKippsClient, get_kipps_client
import app.main as main_module
from app.models.schemas import (
    ConversationSummary,
    InboundMessageEvent,
    Intent,
    KippsContact,
    LeadStage,
    Priority,
)
from app.services.llm_client import LLMClient


@pytest.fixture()
def db_session(tmp_path):
    """Provide an isolated SQLite Session bound to pytest tmp_path."""
    db_file = tmp_path / "test_phase4.db"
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


def _live_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "DATABASE_URL": "sqlite:///:memory:",
        "KIPPS_MODE": "live",
        "LLM_MODE": "mock",
        "KIPPS_API_BASE_URL": "https://backend.kipps.ai",
        "KIPPS_API_KEY": "live-secret-key-123",
        "KIPPS_CRM_SYNC_WEBHOOK_URL": "https://hooks.kipps.ai/crm-sync",
        "KIPPS_FOLLOWUP_WEBHOOK_URL": "https://hooks.kipps.ai/whatsapp",
        "KIPPS_VOICE_WEBHOOK_URL": "https://hooks.kipps.ai/voice",
        "KIPPS_HANDOFF_WEBHOOK_URL": "https://hooks.kipps.ai/handoff",
        "KIPPS_VOICE_ENABLED": True,
        "KIPPS_MAX_DAILY_LIVE_CALLS": 50,
    }
    defaults.update(overrides)
    return Settings(**defaults)


# ---------------------------------------------------------------------------
# 1. LiveKippsClient Headers & Flat Payloads (MockTransport)
# ---------------------------------------------------------------------------


def test_live_kipps_client_headers_and_flat_payloads(db_session) -> None:
    captured: list[dict[str, Any]] = []
    contact_uuid = "11111111-2222-3333-4444-555555555555"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"count": 0, "results": []})
        captured.append(
            {
                "method": request.method,
                "url": str(request.url),
                "headers": dict(request.headers),
                "json": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(200, json={"ok": True, "id": contact_uuid})

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    settings = _live_settings()
    client = get_kipps_client(db_session, settings=settings, http_client=http_client)
    assert isinstance(client, LiveKippsClient)

    # upsert_contact with sync_remote=False -> 0 HTTP requests
    contact = client.upsert_contact(
        KippsContact(
            phone="9876543210",
            name="Rohan",
            city="Pune",
            budget_inr=200000,
            interested_product="Apex ErgoPro Mesh Office Chair",
            lead_score=85,
            priority=Priority.HIGH,
        ),
        sync_remote=False,
    )
    assert contact.phone == "+919876543210"
    assert len(captured) == 0

    # update_stage_and_tags -> native REST POST + optional secondary CRM webhook POST
    updated = client.update_stage_and_tags(
        "9876543210",
        LeadStage.QUOTATION_SENT,
        ["Hot Lead", "Bulk Order"],
        {"quote_id": "QT-101"},
    )
    assert updated.stage == LeadStage.QUOTATION_SENT
    assert updated.contact_id == contact_uuid
    assert len(captured) == 2
    rest_req, crm_req = captured[0], captured[1]
    assert rest_req["method"] == "POST"
    assert rest_req["url"] == "https://backend.kipps.ai/api/v1/contacts/contacts/"
    assert rest_req["headers"]["authorization"] == "Api-Key live-secret-key-123"
    assert rest_req["json"]["phone_number"] == "+919876543210"
    assert rest_req["json"]["source"] == "WHATSAPP"
    assert crm_req["url"] == "https://hooks.kipps.ai/crm-sync"
    assert crm_req["headers"]["authorization"] == "Api-Key live-secret-key-123"
    assert crm_req["json"]["event_type"] == "stage_update"
    assert crm_req["json"]["phone"] == "+919876543210"
    assert crm_req["json"]["lead_stage"] == "QUOTATION_SENT"
    assert crm_req["json"]["tags_csv"] == "Hot Lead, Bulk Order"
    assert crm_req["json"]["custom_fields"]["quote_id"] == "QT-101"

    # send_whatsapp_message
    wa_res = client.send_whatsapp_message("9876543210", "Your quote is ready.")
    assert wa_res["status"] == "sent"
    wa_req = captured[2]
    assert wa_req["url"] == "https://hooks.kipps.ai/whatsapp"
    assert wa_req["json"]["event_type"] == "whatsapp_message"
    assert wa_req["json"]["phone_number"] == "+919876543210"
    assert wa_req["json"]["message"] == "Your quote is ready."
    assert wa_req["json"]["contact_name"] == "Rohan"
    assert wa_req["json"]["lead_stage"] == "QUOTATION_SENT"

    # trigger_voice_call (voice enabled)
    voice_res = client.trigger_voice_call(
        "9876543210", {"customer_name": "Rohan", "language": "en"}
    )
    assert voice_res["status"] == "sent"
    voice_req = captured[3]
    assert voice_req["url"] == "https://hooks.kipps.ai/voice"
    assert voice_req["json"]["event_type"] == "voice_fallback"
    assert voice_req["json"]["customer_name"] == "Rohan"

    # handoff_to_human -> PATCHes Kipps Contact + posts to KIPPS_HANDOFF_WEBHOOK_URL when set
    summary = ConversationSummary(
        intent=Intent.BULK_PURCHASE,
        budget_inr=200000,
        products=["Apex ErgoPro Mesh Office Chair"],
        actions_taken=["quotation_generated:QT-101", "human_handoff_triggered"],
        lead_score=90,
        next_best_action="Manager approval needed",
        current_stage=LeadStage.NEGOTIATION,
        sentiment="positive",
        owner_brief="Rohan requested 18% discount.",
    )
    handoff_res = client.handoff_to_human("9876543210", summary)
    assert handoff_res["status"] == "sent"
    ho_patch_req, ho_req = captured[4], captured[5]
    assert ho_patch_req["method"] == "PATCH"
    assert ho_patch_req["url"] == f"https://backend.kipps.ai/api/v1/contacts/contacts/{contact_uuid}/"
    assert "Needs Human Review" in ho_patch_req["json"]["tags"]
    assert ho_req["url"] == "https://hooks.kipps.ai/handoff"
    assert ho_req["json"]["event_type"] == "human_handoff"
    assert ho_req["json"]["escalated"] is True
    assert ho_req["json"]["lead_score"] == 90
    assert ho_req["json"]["actions_taken_csv"] == "quotation_generated:QT-101, human_handoff_triggered"


# ---------------------------------------------------------------------------
# 2. Retry on 502, No Retry on 400
# ---------------------------------------------------------------------------


def test_live_kipps_client_retries_502_once_and_does_not_retry_400(db_session) -> None:
    attempts: list[int] = []

    def handler_502(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(502, text="Bad Gateway")
        return httpx.Response(200, json={"recovered": True})

    client_502 = LiveKippsClient(
        db_session,
        settings=_live_settings(),
        http_client=httpx.Client(transport=httpx.MockTransport(handler_502)),
    )
    res = client_502.send_whatsapp_message("9876543210", "Retry test")
    assert len(attempts) == 2
    assert res["status"] == "sent"
    assert res["response"] == {"recovered": True}
    assert db_session.scalar(select(func.count(KippsUsageLog.id))) == 1

    # 400 Bad Request must NOT retry
    bad_attempts: list[int] = []

    def handler_400(request: httpx.Request) -> httpx.Response:
        bad_attempts.append(1)
        return httpx.Response(400, json={"error": "bad payload"})

    client_400 = LiveKippsClient(
        db_session,
        settings=_live_settings(),
        http_client=httpx.Client(transport=httpx.MockTransport(handler_400)),
    )
    with pytest.raises(httpx.HTTPStatusError):
        client_400.send_whatsapp_message("9876543210", "Bad payload")
    assert len(bad_attempts) == 1
    assert db_session.scalar(select(func.count(KippsUsageLog.id))) == 2


# ---------------------------------------------------------------------------
# 3. Single-Sync Credit Optimization Across Full LangGraph Turn
# ---------------------------------------------------------------------------


def test_single_sync_credit_optimization_per_langgraph_turn(db_session) -> None:
    posts: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"count": 0, "results": []})
        posts.append(
            {
                "url": str(request.url),
                "json": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(201, json={"id": "22222222-2222-2222-2222-222222222222"})

    settings = _live_settings(KIPPS_CRM_SYNC_WEBHOOK_URL="")
    live_client = LiveKippsClient(
        db_session,
        settings=settings,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    llm = LLMClient(settings=settings)

    result = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="live-opt-1",
            phone="9876500099",
            sender_name="Meera",
            text="Need 20 ergonomic chairs, budget ₹2,50,000.",
        ),
        send_via_kipps=False,
        kipps_client=live_client,
        llm_client=llm,
        settings=settings,
    )

    assert result["duplicate_ignored"] is False
    assert result["business_action_result"]["quote_id"].startswith("QT-")
    # Exactly 1 remote REST CRM write across load_contact + crm_update!
    assert len(posts) == 1
    assert posts[0]["url"] == "https://backend.kipps.ai/api/v1/contacts/contacts/"
    assert posts[0]["json"]["phone_number"] == "+919876500099"
    assert posts[0]["json"]["custom_fields"]["lead_stage"] == LeadStage.QUOTATION_SENT.value

    live_count = db_session.scalar(
        select(func.count(KippsUsageLog.id)).where(KippsUsageLog.mode == "live")
    )
    assert live_count == 1


# ---------------------------------------------------------------------------
# 4. Graceful Degradation on Double 503
# ---------------------------------------------------------------------------


def test_graceful_degradation_when_kipps_crm_returns_503_twice(db_session) -> None:
    attempts = 0

    def handler_503(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.method == "GET":
            return httpx.Response(200, json={"count": 0, "results": []})
        attempts += 1
        return httpx.Response(503, text="Service Unavailable")

    settings = _live_settings(KIPPS_CRM_SYNC_WEBHOOK_URL="")
    live_client = LiveKippsClient(
        db_session,
        settings=settings,
        http_client=httpx.Client(transport=httpx.MockTransport(handler_503)),
    )
    llm = LLMClient(settings=settings)

    result = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="live-503-1",
            phone="9876500088",
            sender_name="Aarav",
            text="Tell me about your ergonomic chairs.",
        ),
        send_via_kipps=False,
        kipps_client=live_client,
        llm_client=llm,
        settings=settings,
    )

    assert attempts == 2  # 1 initial + 1 retry
    assert len(result["reply_text"]) > 0
    assert "AFS-CHR-001" in result["reply_text"]
    crm_trace = next(t for t in result["trace"] if t["node"] == "crm_update")
    assert crm_trace["status"] == "warning"
    assert "crm_sync_warning:" in crm_trace["detail"]


# ---------------------------------------------------------------------------
# 5. API Auth Guard, Minimal Kipps Payload, and /api/v1/kipps/status
# ---------------------------------------------------------------------------


def test_api_auth_minimal_ops_payload_and_kipps_status(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "phase4_api.db"
    test_engine = get_engine(f"sqlite:///{db_file}")
    init_db(target_engine=test_engine)
    TestingSessionLocal = sessionmaker(
        bind=test_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )

    monkeypatch.setattr(db_session_module, "engine", test_engine)
    monkeypatch.setattr(db_session_module, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(main_module, "init_db", lambda: init_db(target_engine=test_engine))

    # Seed 2 live calls for today to test daily_live_calls_used / remaining_live_calls
    with TestingSessionLocal() as db:
        db.add(
            KippsUsageLog(
                mode="live",
                action="crm_stage_sync",
                phone="+919876543210",
                created_at=datetime.now(timezone.utc),
            )
        )
        db.add(
            KippsUsageLog(
                mode="live",
                action="whatsapp_send",
                phone="+919876543210",
                created_at=datetime.now(timezone.utc),
            )
        )
        db.commit()

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("OPSPILOT_API_KEY", "super-secret-ops-key")
    monkeypatch.setenv("KIPPS_MODE", "live")
    monkeypatch.setenv("KIPPS_API_KEY", "kipps-key-xyz")
    monkeypatch.setenv("KIPPS_CRM_SYNC_WEBHOOK_URL", "https://hooks.kipps.ai/crm")
    monkeypatch.setenv("KIPPS_MAX_DAILY_LIVE_CALLS", "50")
    monkeypatch.setenv("LLM_MODE", "mock")

    def fake_httpx_get(url: str, headers: dict[str, str], timeout: float):
        return httpx.Response(
            status_code=200,
            json=[
                {
                    "id": "org-apex-1",
                    "name": "Apex Furniture Org",
                    "available_credits": "950",
                    "can_use_own_api_key": True,
                    "whatsapp_integration_allowed": "true",
                    "plan_name": "Pro",
                }
            ],
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(httpx, "get", fake_httpx_get)

    get_settings.cache_clear()
    try:
        with TestClient(main_module.app) as client:
            # /health always remains public (200 without API key)
            health = client.get("/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            # Missing or wrong key -> 401 on /api/v1/*
            assert client.get("/api/v1/kipps/status").status_code == 401
            assert (
                client.get(
                    "/api/v1/kipps/status",
                    headers={"X-OpsPilot-Key": "wrong"},
                ).status_code
                == 401
            )

            # Valid X-OpsPilot-Key -> 200
            status_resp = client.get(
                "/api/v1/kipps/status?verify=true",
                headers={"X-OpsPilot-Key": "super-secret-ops-key"},
            )
            assert status_resp.status_code == 200
            s_data = status_resp.json()
            assert s_data["kipps_mode"] == "live"
            assert s_data["voice_enabled"] is False
            assert s_data["daily_live_calls_used"] == 2
            assert s_data["daily_live_calls_cap"] == 50
            assert s_data["remaining_live_calls"] == 48
            assert s_data["webhooks_configured"] == {
                "contacts_rest_api": True,
                "followup_campaign": False,
                "voice_campaign": False,
                "handoff_campaign": False,
                "crm_sync_webhook": True,
            }
            assert s_data["kipps_available_credits"] == "950"
            assert s_data["organization_name"] == "Apex Furniture Org"
            assert s_data["credentials_check"] == {
                "valid": True,
                "organization_id": "org-apex-1",
                "organization_name": "Apex Furniture Org",
                "available_credits": "950",
                "can_use_own_api_key": True,
                "whatsapp_integration_allowed": "true",
                "plan_name": "Pro",
            }

            # Valid Authorization: Bearer -> 200 & minimal Kipps API Function payload (no message_id/timestamp)
            monkeypatch.setenv("KIPPS_MODE", "mock")
            get_settings.cache_clear()
            ops_resp = client.post(
                "/api/v1/ops/process",
                headers={"Authorization": "Bearer super-secret-ops-key"},
                json={
                    "phone": "9876543210",
                    "sender_name": "Kipps Agent User",
                    "text": "Do you have motorized desks in stock?",
                },
            )
            assert ops_resp.status_code == 200
            ops_data = ops_resp.json()
            assert ops_data["duplicate_ignored"] is False
            assert "AFS-DSK-002" in ops_data["reply_text"]
    finally:
        get_settings.cache_clear()
        test_engine.dispose()
