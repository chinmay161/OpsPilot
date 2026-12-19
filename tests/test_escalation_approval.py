"""Unit tests for idempotent owner approval, PENDING_APPROVAL -> ISSUED quote promotion,
signed PDF customer confirmation message, and Kipps handoff campaign webhook dispatch.
"""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import sys
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings, build_quotation_pdf_url
from app.db.models import ContactMirror, Conversation, KippsOutbox, Quotation
from app.db.session import get_engine, init_db
from app.integrations.kipps_client import LiveKippsClient, MockKippsClient
from app.models.schemas import KippsContact, LeadStage
from app.services.dashboard_service import resolve_escalation


@pytest.fixture()
def db_session(tmp_path):
    engine = get_engine(f"sqlite:///{tmp_path / 'escalation_approval.db'}")
    init_db(target_engine=engine)
    SessionLocal = sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _seed_escalated_lead(db, phone: str = "+919152792707", quote_id: str = "QT-ESC01") -> None:
    contact = KippsContact(
        phone=phone,
        name="Chinmay",
        stage=LeadStage.NEGOTIATION,
        tags=["Discount Escalation"],
    )
    db.add(
        ContactMirror(
            phone=phone,
            kipps_contact_id="mock_esc_1",
            data_json=contact.model_dump_json(),
        )
    )
    db.add(
        Conversation(
            id="conv_esc_1",
            phone=phone,
            stage=LeadStage.NEGOTIATION.value,
            language="en",
            escalated=True,
            messages_json=json.dumps(
                [{"role": "user", "text": "Can you give 15% discount on 10 chairs?"}]
            ),
            trace_json=json.dumps([]),
            summary_json=json.dumps(
                {"current_stage": "NEGOTIATION", "owner_brief": "Requested 15% discount"}
            ),
        )
    )
    db.add(
        Quotation(
            quote_id=quote_id,
            phone=phone,
            items_json=json.dumps(
                [{"sku": "AFS-CHR-001", "name": "Apex ErgoPro", "quantity": 10, "unit_price_inr": "12500"}]
            ),
            subtotal_inr=Decimal("125000.00"),
            discount_pct=15.0,
            gst_inr=Decimal("19125.00"),
            total_inr=Decimal("125375.00"),
            status="PENDING_APPROVAL",
        )
    )
    db.commit()


def test_approve_promotes_pending_quote_sends_signed_pdf_and_is_idempotent(
    db_session,
) -> None:
    _seed_escalated_lead(db_session)
    settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        PUBLIC_BASE_URL="https://opspilot.onrender.com/",
        OPSPILOT_API_KEY="api-secret-99",
        KIPPS_MODE="mock",
    )
    kipps = MockKippsClient(db_session, settings=settings)

    res = resolve_escalation(
        db=db_session,
        kipps_client=kipps,
        phone="+919152792707",
        resolution_note="Approved 15% discount",
        next_stage=LeadStage.NEGOTIATION,
        settings=settings,
    )

    assert res["duplicate_ignored"] is False
    assert res["escalated"] is False
    assert res["approved_quote_id"] == "QT-ESC01"
    assert res["customer_notified"] is True
    assert res["notification_status"] == "MOCK_SENT"
    expected_pdf = build_quotation_pdf_url("QT-ESC01", settings)
    assert res["pdf_url"] == expected_pdf

    # Quotation promoted PENDING_APPROVAL -> ISSUED
    quote = db_session.get(Quotation, "QT-ESC01")
    assert quote is not None and quote.status == "ISSUED"

    # Outbound confirmation message saved in transcript with signed PDF & total
    conv = db_session.get(Conversation, "conv_esc_1")
    assert conv is not None
    msgs = json.loads(conv.messages_json)
    audit_msgs = [m for m in msgs if m.get("role") == "system" and m.get("author") == "owner"]
    out_msgs = [m for m in msgs if m.get("role") == "assistant" and m.get("author") == "owner_resolution"]
    assert len(audit_msgs) == 1
    assert len(out_msgs) == 1
    assert expected_pdf in out_msgs[0]["text"]
    assert "QT-ESC01" in out_msgs[0]["text"]
    assert "1,25,375" in out_msgs[0]["text"]
    assert "Yes, confirm" in out_msgs[0]["text"]

    # Outbox record written with template name
    assert len(kipps.outbox) == 1
    assert kipps.outbox[0]["template_name"] == "opspilot_order_escalation_update"
    assert expected_pdf in kipps.outbox[0]["text"]

    # Second identical approve call is idempotent
    res2 = resolve_escalation(
        db=db_session,
        kipps_client=kipps,
        phone="+919152792707",
        resolution_note="Approved 15% discount",
        next_stage=LeadStage.NEGOTIATION,
        settings=settings,
    )
    assert res2["duplicate_ignored"] is True
    assert res2["customer_notified"] is False
    assert res2["notification_status"] == "SKIPPED_DUPLICATE"

    db_session.refresh(conv)
    msgs2 = json.loads(conv.messages_json)
    assert len([m for m in msgs2 if m.get("role") == "system" and m.get("author") == "owner"]) == 1
    assert len([m for m in msgs2 if m.get("role") == "assistant" and m.get("author") == "owner_resolution"]) == 1
    assert len(kipps.outbox) == 1


def test_live_approve_dispatches_campaign_webhook_or_marks_skipped(
    db_session,
) -> None:
    # A. Configured KIPPS_HANDOFF_CAMPAIGN_WEBHOOK_URL -> SENT with template_params
    _seed_escalated_lead(db_session, phone="+919152792707", quote_id="QT-LIVE1")
    webhook_posts: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"results": []})
        body = json.loads(request.content.decode("utf-8"))
        if "campaign/webhook/handoff" in str(request.url):
            webhook_posts.append(body)
            return httpx.Response(200, json={"queued": True})
        return httpx.Response(201, json={"id": "44444444-5555-6666-7777-888888888888"})

    live_settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        PUBLIC_BASE_URL="https://opspilot.onrender.com",
        OPSPILOT_API_KEY="api-secret-live",
        KIPPS_MODE="live",
        KIPPS_API_KEY="kipps-key",
        KIPPS_HANDOFF_CAMPAIGN_WEBHOOK_URL="https://backend.kipps.ai/campaign/webhook/handoff/inbound/",
    )
    live = LiveKippsClient(
        db_session,
        settings=live_settings,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    res = resolve_escalation(
        db=db_session,
        kipps_client=live,
        phone="+919152792707",
        resolution_note="Approved 15%",
        next_stage=LeadStage.NEGOTIATION,
        settings=live_settings,
    )
    assert res["customer_notified"] is True
    assert res["notification_status"] == "SENT"
    assert len(webhook_posts) == 1
    assert webhook_posts[0]["template_name"] == "opspilot_order_escalation_update"
    assert webhook_posts[0]["template_params"][0] == "Chinmay"
    assert webhook_posts[0]["template_params"][1] == "QT-LIVE1"

    # B. Unconfigured KIPPS_HANDOFF_CAMPAIGN_WEBHOOK_URL -> SKIPPED outbox row, no crash
    unconf_settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        PUBLIC_BASE_URL="https://opspilot.onrender.com",
        OPSPILOT_API_KEY="api-secret-live",
        KIPPS_MODE="live",
        KIPPS_API_KEY="kipps-key",
        KIPPS_HANDOFF_CAMPAIGN_WEBHOOK_URL="",
    )
    live_unconf = LiveKippsClient(
        db_session,
        settings=unconf_settings,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    res_skip = resolve_escalation(
        db=db_session,
        kipps_client=live_unconf,
        phone="+919152792707",
        resolution_note="Follow-up approval note",
        next_stage=LeadStage.NEGOTIATION,
        settings=unconf_settings,
    )
    assert res_skip["customer_notified"] is False
    assert res_skip["notification_status"] == "SKIPPED"
    outbox_rows = list(db_session.scalars(select(KippsOutbox).where(KippsOutbox.mode == "live")))
    payloads = [json.loads(r.payload_json) for r in outbox_rows]
    assert any(p["status"] == "SKIPPED" and "KIPPS_HANDOFF_CAMPAIGN_WEBHOOK_URL" in p["reason"] for p in payloads)


def test_frontend_disables_escalation_buttons_while_inflight() -> None:
    js = Path("app/static/app.js").read_text(encoding="utf-8")
    assert "state.resolvingEscalation" in js
    assert "btn-resolve-neg" in js
    assert "btn-resolve-won" in js
    assert "btn-resolve-lost" in js
    assert "btn.disabled = true" in js
