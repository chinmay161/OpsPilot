"""Phase 5 tests: OpsPilot SaaS dashboard HTML serving, telemetry overview, seed/reset, and escalation resolution."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings, get_settings
from app.db.models import (
    Appointment,
    ContactMirror,
    Conversation,
    FollowUp,
    KippsUsageLog,
    ProcessedMessage,
    Quotation,
)
import app.db.session as db_session_module
from app.db.session import get_engine, init_db
from app.integrations.kipps_client import MockKippsClient
import app.main as main_module
from app.models.schemas import FollowUpStatus, LeadStage


@pytest.fixture()
def dashboard_client(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Provide an isolated TestClient backed by a fresh SQLite DB and shared MockKippsClient."""
    db_file = tmp_path / "phase5_dashboard.db"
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

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("KIPPS_MODE", "mock")
    monkeypatch.setenv("LLM_MODE", "mock")
    monkeypatch.setenv("OPSPILOT_API_KEY", "")

    shared_outbox: list[dict[str, Any]] = []

    class SharedOutboxMockKippsClient(MockKippsClient):
        def __init__(self, db, settings=None) -> None:
            super().__init__(db, settings=settings)
            self.outbox = shared_outbox

    monkeypatch.setattr(
        "app.api.routes.get_kipps_client",
        lambda db, settings=None: SharedOutboxMockKippsClient(db, settings=settings),
    )

    get_settings.cache_clear()
    try:
        with TestClient(main_module.app) as client:
            yield client, TestingSessionLocal, shared_outbox
    finally:
        get_settings.cache_clear()
        test_engine.dispose()


def test_dashboard_html_and_static_assets_served(dashboard_client) -> None:
    client, _SessionLocal, _outbox = dashboard_client

    root_resp = client.get("/")
    assert root_resp.status_code == 200
    assert "text/html" in root_resp.headers["content-type"]
    assert "OpsPilot" in root_resp.text

    css_resp = client.get("/static/styles.css")
    assert css_resp.status_code == 200

    js_resp = client.get("/static/app.js")
    assert js_resp.status_code == 200


def test_dashboard_overview_empty_db_returns_zeroed_kpis(dashboard_client) -> None:
    client, _SessionLocal, _outbox = dashboard_client

    resp = client.get("/api/v1/dashboard/overview")
    assert resp.status_code == 200
    data = resp.json()

    assert data["business"]["name"] == "Apex Furniture Studio"
    kpis = data["kpis"]
    assert kpis["total_leads"] == 0
    assert kpis["qualified_leads"] == 0
    assert kpis["won_leads"] == 0
    assert kpis["pending_followups"] == 0
    assert kpis["escalations"] == 0
    assert kpis["ai_resolved"] == 0
    assert kpis["conversion_rate_pct"] == 0.0
    assert kpis["pipeline_value_inr"] == 0.0
    assert set(data["pipeline"].keys()) == {stage.value for stage in LeadStage}
    assert data["leads"] == []
    assert data["followups"] == []


def test_demo_seed_populates_four_journeys_at_zero_live_credits(
    dashboard_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, SessionLocal, _outbox = dashboard_client

    # Even if live keys/mode are configured in env, seed must burn 0 live Kipps credits
    monkeypatch.setenv("KIPPS_MODE", "live")
    monkeypatch.setenv("LLM_MODE", "live")
    get_settings.cache_clear()

    seed_resp = client.post("/api/v1/demo/seed")
    assert seed_resp.status_code == 200
    seed_data = seed_resp.json()
    assert seed_data["status"] == "seeded"
    assert seed_data["scenarios"] == 4

    overview = seed_data["overview"]
    kpis = overview["kpis"]
    assert kpis["total_leads"] == 4
    assert kpis["qualified_leads"] == 4
    assert kpis["won_leads"] == 1
    assert kpis["escalations"] == 1
    assert kpis["ai_resolved"] == 3
    assert kpis["conversion_rate_pct"] == pytest.approx(25.0)
    assert kpis["kipps_live_calls_today"] == 0
    assert kpis["pending_followups"] == 8  # Rajesh (4) + Amit (4)

    stages_present = {lead["stage"] for lead in overview["leads"]}
    assert stages_present == {
        LeadStage.QUOTATION_SENT.value,
        LeadStage.NEGOTIATION.value,
        LeadStage.QUALIFIED.value,
        LeadStage.WON.value,
    }

    # Verify Hindi lead has Lang:HI tag and English owner_brief
    amit = next(l for l in overview["leads"] if l["phone"] == "+919833445566")
    assert "Lang:HI" in amit["tags"]
    assert amit["owner_brief"].isascii()

    # Verify escalated lead (Priya)
    priya = next(l for l in overview["leads"] if l["phone"] == "+919819223344")
    assert priya["escalated"] is True
    assert priya["stage"] == LeadStage.NEGOTIATION.value

    # Verify enriched /api/v1/conversations/{phone} for Rajesh (+919820112233)
    conv_resp = client.get("/api/v1/conversations/9820112233")
    assert conv_resp.status_code == 200
    conv_data = conv_resp.json()
    assert len(conv_data["quotations"]) >= 1
    pending_rajesh = [
        f for f in conv_data["followups"] if f["status"] == FollowUpStatus.PENDING.value
    ]
    cancelled_rajesh = [
        f for f in conv_data["followups"] if f["status"] == FollowUpStatus.CANCELLED.value
    ]
    assert len(pending_rajesh) == 4
    assert len(cancelled_rajesh) == 4
    assert isinstance(conv_data["appointments"], list)

    with SessionLocal() as db:
        live_logs = db.scalar(
            select(func.count(KippsUsageLog.id)).where(KippsUsageLog.mode == "live")
        )
        assert live_logs == 0


def test_resolve_escalation_and_demo_reset_preserves_usage_log(dashboard_client) -> None:
    client, SessionLocal, _outbox = dashboard_client

    # Seed a live credit audit row that MUST survive reset_demo_data
    with SessionLocal() as db:
        db.add(
            KippsUsageLog(
                mode="live",
                action="crm_stage_sync",
                phone="+919819223344",
                created_at=datetime.now(timezone.utc),
            )
        )
        db.commit()

    assert client.post("/api/v1/demo/seed").status_code == 200

    # Add a pending follow-up on Priya (+919819223344) to confirm WON cancels pending follow-ups
    with SessionLocal() as db:
        db.add(
            FollowUp(
                id="fu_priya_pending",
                phone="+919819223344",
                step_number=1,
                channel="WHATSAPP",
                scheduled_for=datetime.now(timezone.utc),
                message_template="Reminder",
                status=FollowUpStatus.PENDING.value,
            )
        )
        db.commit()

    # 404 on unknown phone (with payment_verified=True so the WON guard passes)
    missing = client.post(
        "/api/v1/conversations/9000000000/resolve",
        json={"resolution_note": "Unknown", "next_stage": "WON", "payment_verified": True},
    )
    assert missing.status_code == 404

    # Resolve Priya's escalation to WON
    res_resp = client.post(
        "/api/v1/conversations/9819223344/resolve",
        json={
            "resolution_note": "Approved 15% custom discount and payment collected",
            "next_stage": "WON",
            "payment_verified": True,
        },
    )
    assert res_resp.status_code == 200
    res_data = res_resp.json()
    assert res_data["escalated"] is False
    assert res_data["stage"] == LeadStage.WON.value
    assert res_data["cancelled_followups"] == 1
    assert "Owner Reviewed" in res_data["contact"]["tags"]

    conv_after = client.get("/api/v1/conversations/9819223344").json()
    assert conv_after["escalated"] is False
    assert conv_after["stage"] == LeadStage.WON.value
    assert all(
        fu["status"] != FollowUpStatus.PENDING.value for fu in conv_after["followups"]
    )

    # Reset demo data -> clears demo tables, preserves kipps_usage_log
    reset_resp = client.post("/api/v1/demo/reset")
    assert reset_resp.status_code == 200
    assert reset_resp.json()["status"] == "reset"

    with SessionLocal() as db:
        assert db.scalar(select(func.count(ContactMirror.phone))) == 0
        assert db.scalar(select(func.count(Conversation.id))) == 0
        assert db.scalar(select(func.count(Quotation.quote_id))) == 0
        assert db.scalar(select(func.count(Appointment.appointment_id))) == 0
        assert db.scalar(select(func.count(FollowUp.id))) == 0
        assert db.scalar(select(func.count(ProcessedMessage.message_id))) == 0
        # Live audit log row preserved!
        assert (
            db.scalar(
                select(func.count(KippsUsageLog.id)).where(KippsUsageLog.mode == "live")
            )
            >= 1
        )
