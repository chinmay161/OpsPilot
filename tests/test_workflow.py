"""End-to-end Phase 2 LangGraph workflow and API tests (zero-cost mock mode)."""

from __future__ import annotations

from pathlib import Path
import sys
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings, get_settings
import app.db.session as db_session_module
from app.db.session import get_engine, init_db
from app.graph.workflow import get_workflow_mermaid, run_opspilot_turn
from app.integrations.kipps_client import MockKippsClient
import app.main as main_module
from app.models.schemas import InboundMessageEvent, LeadStage
from app.services.llm_client import LLMClient


@pytest.fixture()
def db_session(tmp_path):
    """Provide an isolated SQLite Session bound to pytest tmp_path."""
    db_file = tmp_path / "test_phase2.db"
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


@pytest.fixture()
def mock_settings(tmp_path) -> Settings:
    return Settings(
        DATABASE_URL=f"sqlite:///{tmp_path / 'test_phase2.db'}",
        KIPPS_MODE="mock",
        LLM_MODE="mock",
    )


@pytest.fixture()
def api_client(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Provide a TestClient backed by an isolated SQLite database and shared MockKippsClient."""
    db_file = tmp_path / "api_phase2.db"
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
            yield client, shared_outbox
    finally:
        get_settings.cache_clear()
        test_engine.dispose()


# ---------------------------------------------------------------------------
# 1. Bulk Purchase Journey (Multi-Turn)
# ---------------------------------------------------------------------------


def test_bulk_purchase_journey_multiturn(db_session, mock_settings: Settings) -> None:
    kipps = MockKippsClient(db_session, settings=mock_settings)
    llm = LLMClient(settings=mock_settings)

    # Turn 1: initial product enquiry
    turn1 = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="msg-bulk-1",
            phone="9876543210",
            sender_name="Rohan Mehta",
            text="Hi, tell me about your ergonomic office chairs and prices.",
        ),
        send_via_kipps=True,
        kipps_client=kipps,
        llm_client=llm,
        settings=mock_settings,
    )

    assert turn1["duplicate_ignored"] is False
    assert turn1["contact"]["stage"] == LeadStage.QUALIFIED.value
    assert "inventory_lookup" in turn1["actions_taken"]
    assert "Returning Customer" not in turn1["contact"]["tags"]
    assert "AFS-CHR-001" in turn1["reply_text"]

    # Turn 2: bulk purchase (25 ergonomic chairs, budget INR 2,00,000)
    turn2 = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="msg-bulk-2",
            phone="+91 98765-43210",
            sender_name="Rohan Mehta",
            text="Great, we need 25 ergonomic chairs, budget ₹2,00,000.",
        ),
        send_via_kipps=True,
        kipps_client=kipps,
        llm_client=llm,
        settings=mock_settings,
    )

    assert turn2["duplicate_ignored"] is False
    assert turn2["escalated"] is False
    assert turn2["contact"]["stage"] == LeadStage.QUOTATION_SENT.value

    action_res = turn2["business_action_result"]
    assert action_res["quote_id"].startswith("QT-")
    assert action_res["sku"] == "AFS-CHR-001"
    assert action_res["quantity"] == 25
    assert action_res["discount_pct"] == pytest.approx(8.0)
    assert action_res["gst_inr"] == pytest.approx(51750.0)
    assert action_res["total_inr"] == pytest.approx(339250.0)
    assert action_res["requires_approval"] is False

    tags = turn2["contact"]["tags"]
    assert "Hot Lead" in tags
    assert "Bulk Order" in tags
    assert "Returning Customer" in tags
    assert "Lang:EN" in tags

    trace_nodes = [entry["node"] for entry in turn2["trace"]]
    assert trace_nodes == [
        "receive_message",
        "load_contact",
        "analyze_and_qualify",
        "execute_business_action",
        "crm_update",
        "schedule_followups",
        "generate_summary",
        "compose_reply",
        "persist_and_send",
    ]
    assert action_res["quote_id"] in turn2["reply_text"]
    assert "339250" in turn2["reply_text"]


# ---------------------------------------------------------------------------
# 2. Discount Escalation (> 10%)
# ---------------------------------------------------------------------------


def test_discount_escalation_over_auto_limit(db_session, mock_settings: Settings) -> None:
    kipps = MockKippsClient(db_session, settings=mock_settings)
    llm = LLMClient(settings=mock_settings)

    res = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="msg-disc-1",
            phone="9822012345",
            sender_name="Ananya Joshi",
            text="Can you give me 18% discount on 15 ergonomic chairs?",
        ),
        send_via_kipps=True,
        kipps_client=kipps,
        llm_client=llm,
        settings=mock_settings,
    )

    assert res["business_action_result"]["requires_approval"] is True
    assert res["escalated"] is True
    assert "auto-approval" in (res["escalation_reason"] or "").lower()
    assert res["contact"]["stage"] == LeadStage.NEGOTIATION.value

    tags = res["contact"]["tags"]
    assert "Needs Human Review" in tags
    assert "Discount Requested" in tags

    assert "human_handoff_triggered" in res["actions_taken"]
    handoff_entries = [m for m in kipps.outbox if m["channel"] == "human_handoff"]
    assert len(handoff_entries) == 1
    assert handoff_entries[0]["phone"] == "+919822012345"

    directives = res["kipps_agent_directives"]
    assert directives["should_assign_human"] is True
    assert directives["owner_notification_text"]

    summary = res["summary"]
    assert summary is not None
    assert summary["current_stage"] == LeadStage.NEGOTIATION.value
    assert summary["owner_brief"]


# ---------------------------------------------------------------------------
# 3. Low-Confidence Escalation
# ---------------------------------------------------------------------------


def test_low_confidence_ambiguous_message_escalates(db_session, mock_settings: Settings) -> None:
    kipps = MockKippsClient(db_session, settings=mock_settings)
    llm = LLMClient(settings=mock_settings)

    res = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="msg-ambig-1",
            phone="9811122233",
            sender_name="Vikram",
            text="asdf qwerty ??? blorp xyz",
        ),
        send_via_kipps=True,
        kipps_client=kipps,
        llm_client=llm,
        settings=mock_settings,
    )

    assert res["qualification"]["confidence"] < 0.70
    assert res["escalated"] is True
    assert "human_handoff_triggered" in res["actions_taken"]
    assert "Needs Human Review" in res["contact"]["tags"]
    assert res["kipps_agent_directives"]["should_assign_human"] is True
    assert any(m["channel"] == "human_handoff" for m in kipps.outbox)
    assert len(res["reply_text"]) > 0


# ---------------------------------------------------------------------------
# 4. Multilingual (Hindi + Marathi) with English Summary
# ---------------------------------------------------------------------------


def test_multilingual_hindi_and_marathi_with_english_summary(
    db_session, mock_settings: Settings
) -> None:
    kipps = MockKippsClient(db_session, settings=mock_settings)
    llm = LLMClient(settings=mock_settings)

    # Hindi enquiry
    hi_res = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="msg-hi-1",
            phone="9820011122",
            sender_name="Suresh",
            text="मुझे ऑफिस के लिए एर्गोनोमिक कुर्सी चाहिए, भाव बताइए",
        ),
        send_via_kipps=False,
        kipps_client=kipps,
        llm_client=llm,
        settings=mock_settings,
    )

    assert hi_res["language"] == "hi"
    assert "Lang:HI" in hi_res["contact"]["tags"]
    assert any("\u0900" <= ch <= "\u097f" for ch in hi_res["reply_text"])
    assert hi_res["summary"]["owner_brief"].isascii()

    # Marathi enquiry
    mr_res = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="msg-mr-1",
            phone="9820033344",
            sender_name="Sneha",
            text="मला एर्गोनोमिक खुर्ची बद्दल माहिती पाहिजे, दर किती आहे?",
        ),
        send_via_kipps=False,
        kipps_client=kipps,
        llm_client=llm,
        settings=mock_settings,
    )

    assert mr_res["language"] == "mr"
    assert "Lang:MR" in mr_res["contact"]["tags"]
    assert any("\u0900" <= ch <= "\u097f" for ch in mr_res["reply_text"])
    assert mr_res["summary"]["owner_brief"].isascii()


# ---------------------------------------------------------------------------
# 5. Webhook Idempotency
# ---------------------------------------------------------------------------


def test_webhook_idempotency_prevents_duplicate_send(api_client) -> None:
    client, outbox = api_client
    payload = {
        "id": "kipps-dup-001",
        "from": "9876500011",
        "name": "Priya Nair",
        "text": "Do you have motorized desks in stock?",
    }

    first = client.post("/api/v1/webhooks/kipps", json=payload)
    assert first.status_code == 200
    first_data = first.json()
    assert first_data["duplicate_ignored"] is False
    whatsapp_sends = [m for m in outbox if m["channel"] == "whatsapp"]
    assert len(whatsapp_sends) == 1

    second = client.post("/api/v1/webhooks/kipps", json=payload)
    assert second.status_code == 200
    second_data = second.json()
    assert second_data["duplicate_ignored"] is True
    assert second_data["trace"][0]["status"] == "duplicate"
    whatsapp_sends_after = [m for m in outbox if m["channel"] == "whatsapp"]
    assert len(whatsapp_sends_after) == 1


# ---------------------------------------------------------------------------
# 6. Appointment Booking, Order Lookup, Payment Link
# ---------------------------------------------------------------------------


def test_appointment_order_and_payment_workflows(db_session, mock_settings: Settings) -> None:
    kipps = MockKippsClient(db_session, settings=mock_settings)
    llm = LLMClient(settings=mock_settings)

    # Appointment booking (with valid slot)
    apt_res = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="msg-apt-1",
            phone="9765077889",
            sender_name="Karan",
            text="Please book a showroom visit for 2026-12-12 11:00 IST.",
        ),
        kipps_client=kipps,
        llm_client=llm,
        settings=mock_settings,
    )
    assert "appointment_booked" in apt_res["actions_taken"]
    assert apt_res["business_action_result"]["appointment_id"].startswith("APT-")
    assert "Appointment Booked" in apt_res["contact"]["tags"]
    assert "2026-12-12 11:00 IST" in apt_res["reply_text"]

    # Order status lookup (seeded sample order AFS-ORD-1001 for +919823011223)
    ord_res = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="msg-ord-1",
            phone="9823011223",
            text="Where is my order AFS-ORD-1001?",
        ),
        kipps_client=kipps,
        llm_client=llm,
        settings=mock_settings,
    )
    assert "order_lookup" in ord_res["actions_taken"]
    assert ord_res["business_action_result"]["found"] is True
    assert ord_res["business_action_result"]["order"]["status"] == "DISPATCHED"
    assert "AFS-ORD-1001" in ord_res["reply_text"]
    assert "DISPATCHED" in ord_res["reply_text"]

    # Payment link generation against unpaid sample order AFS-ORD-1003 (+919765077889)
    pay_res = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="msg-pay-1",
            phone="9765077889",
            text="Please send me the UPI payment link.",
        ),
        kipps_client=kipps,
        llm_client=llm,
        settings=mock_settings,
    )
    assert "payment_link_generated" in pay_res["actions_taken"]
    assert "Payment Pending" in pay_res["contact"]["tags"]
    pay_url = pay_res["business_action_result"]["payment_url"]
    assert pay_url.startswith("https://pay.opspilot.local/upi/")
    assert pay_url in pay_res["reply_text"]


# ---------------------------------------------------------------------------
# 7. FastAPI Routes Integration
# ---------------------------------------------------------------------------


def test_api_routes_end_to_end(api_client) -> None:
    client, _outbox = api_client

    # 1) POST /api/v1/ops/process
    ops_resp = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "api-msg-1",
            "phone": "9900112233",
            "sender_name": "Meera",
            "text": "Need 10 ergonomic chairs for our office.",
        },
    )
    assert ops_resp.status_code == 200
    ops_data = ops_resp.json()
    assert ops_data["duplicate_ignored"] is False
    assert ops_data["business_action_result"]["quote_id"].startswith("QT-")
    assert ops_data["contact"]["stage"] == LeadStage.QUOTATION_SENT.value

    # 2) GET /api/v1/conversations/{phone}
    conv_resp = client.get("/api/v1/conversations/9900112233")
    assert conv_resp.status_code == 200
    conv_data = conv_resp.json()
    assert conv_data["phone"] == "+919900112233"
    assert conv_data["stage"] == LeadStage.QUOTATION_SENT.value
    assert len(conv_data["messages"]) == 2
    assert len(conv_data["trace"]) >= 7
    assert conv_data["summary"] is not None

    missing_conv = client.get("/api/v1/conversations/9000000000")
    assert missing_conv.status_code == 404

    # 3) GET /api/v1/graph/mermaid
    mermaid_resp = client.get("/api/v1/graph/mermaid")
    assert mermaid_resp.status_code == 200
    mermaid_text = mermaid_resp.json()["mermaid"]
    assert "receive_message" in mermaid_text
    assert "analyze_and_qualify" in mermaid_text
    assert "persist_and_send" in mermaid_text
    assert mermaid_text == get_workflow_mermaid()

    # 4) Modular tools endpoints
    inv_resp = client.get("/api/v1/tools/inventory", params={"q": "desk"})
    assert inv_resp.status_code == 200
    assert inv_resp.json()["count"] >= 1

    quote_resp = client.post(
        "/api/v1/tools/quotation",
        json={"phone": "9900112233", "sku": "AFS-CHR-001", "quantity": 12},
    )
    assert quote_resp.status_code == 200
    assert quote_resp.json()["quote_id"].startswith("QT-")

    apt_resp = client.post(
        "/api/v1/tools/appointment",
        json={
            "phone": "9900112233",
            "preferred_slot": "2026-12-13 11:00 IST",
            "purpose": "Chair demo",
        },
    )
    assert apt_resp.status_code == 200
    assert apt_resp.json()["appointment_id"].startswith("APT-")

    ord_resp = client.get(
        "/api/v1/tools/order-status",
        params={"phone": "9823011223", "order_id": "AFS-ORD-1001"},
    )
    assert ord_resp.status_code == 200
    assert ord_resp.json()["found"] is True

    pay_resp = client.post(
        "/api/v1/tools/payment-link",
        json={"phone": "9900112233", "amount_inr": 50000, "reference_id": "QT-API-1"},
    )
    assert pay_resp.status_code == 200
    assert pay_resp.json()["payment_url"].startswith("https://pay.opspilot.local/upi/")
