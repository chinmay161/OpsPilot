"""Regression tests for Kipps 400 diagnostics and P0/P1 workflow gap fixes (GAP-01..09, 12..15)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings, get_settings, load_business_config
from app.db.models import ContactMirror, Conversation, FollowUp, KippsOutbox, Quotation
import app.db.session as db_session_module
from app.db.session import get_engine, init_db
from app.graph.workflow import run_opspilot_turn
from app.integrations.kipps_client import LiveKippsClient, MockKippsClient
import app.main as main_module
from app.models.schemas import (
    FollowUpChannel,
    FollowUpStatus,
    InboundMessageEvent,
    Intent,
    KippsContact,
    LeadStage,
    QualificationResult,
)
from app.services.business_actions import BusinessActionsService
from app.services.dashboard_service import resolve_escalation
from app.services.followup_service import FollowUpService
from app.services.llm_client import LLMClient, extract_discount_pct_from_text


@pytest.fixture
def api_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "gap_fixes.db"
    test_engine = get_engine(f"sqlite:///{db_file.as_posix()}")
    init_db(target_engine=test_engine)
    TestingSessionLocal = sessionmaker(
        bind=test_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )
    monkeypatch.setattr(db_session_module, "engine", test_engine)
    monkeypatch.setattr(db_session_module, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(
        main_module, "init_db", lambda: init_db(target_engine=test_engine)
    )
    monkeypatch.setenv("KIPPS_MODE", "mock")
    monkeypatch.setenv("LLM_MODE", "mock")
    monkeypatch.setenv("OPSPILOT_API_KEY", "")
    monkeypatch.setenv("KIPPS_API_KEY", "")
    monkeypatch.setenv("OWNER_PHONE", "+919900112233")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://opspilot.test")
    get_settings.cache_clear()

    try:
        with TestClient(main_module.app) as client:
            yield client, TestingSessionLocal
    finally:
        test_engine.dispose()
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 1. Kipps whatsapp-status 400 error body diagnostics
# ---------------------------------------------------------------------------


def test_kipps_whatsapp_status_400_surfaces_response_body(
    api_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client, SessionLocal = api_app
    monkeypatch.setenv("KIPPS_MODE", "live")
    monkeypatch.setenv("KIPPS_API_KEY", "test-key")
    monkeypatch.setenv("KIPPS_BASE_URL", "https://api.kipps.test")
    get_settings.cache_clear()
    settings = get_settings()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            text='{"detail":"Invalid campaign UUID for whatsapp-status"}',
        )

    with SessionLocal() as db:
        client = LiveKippsClient(
            db,
            settings=settings,
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        rows = client.fetch_campaign_whatsapp_statuses("bad-uuid-123")
        assert rows == []
        assert client.last_status_error is not None
        assert client.last_status_error.startswith("HTTP 400:")
        assert "Invalid campaign UUID for whatsapp-status" in client.last_status_error


# ---------------------------------------------------------------------------
# GAP-01: Payment link blocked for PENDING_APPROVAL quote
# ---------------------------------------------------------------------------


def test_gap01_payment_link_blocked_for_pending_approval_quote(api_app) -> None:
    client, SessionLocal = api_app
    phone = "+919800001001"

    r1 = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "g01-1",
            "phone": phone,
            "sender_name": "Rohan",
            "text": "Give me 18% discount on 15 standing desks",
        },
    )
    assert r1.status_code == 200
    assert r1.json()["escalated"] is True
    assert r1.json()["business_action_result"]["status"] == "PENDING_APPROVAL"

    r2 = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "g01-2",
            "phone": phone,
            "sender_name": "Rohan",
            "text": "Send me the payment link",
        },
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["business_action_result"]["action"] == "payment_link_pending_approval"
    assert "payment_url" not in d2["business_action_result"]
    assert "payment_link_blocked_pending_approval" in d2["actions_taken"]
    assert "approval" in d2["reply_text"].lower()


# ---------------------------------------------------------------------------
# GAP-02: Escalation persists across follow-up customer messages
# ---------------------------------------------------------------------------


def test_gap02_followup_message_preserves_escalation(api_app) -> None:
    client, SessionLocal = api_app
    phone = "+919800001002"

    r1 = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "g02-1",
            "phone": phone,
            "sender_name": "Sneha",
            "text": "Give me 18% discount on 10 ergonomic chairs",
        },
    )
    assert r1.status_code == 200
    assert r1.json()["escalated"] is True

    r2 = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "g02-2",
            "phone": phone,
            "sender_name": "Sneha",
            "text": "Do you have chairs in stock?",
        },
    )
    assert r2.status_code == 200
    assert r2.json()["escalated"] is True

    with SessionLocal() as db:
        conv = db.scalar(select(Conversation).where(Conversation.phone == phone))
        assert conv is not None and conv.escalated is True


# ---------------------------------------------------------------------------
# GAP-03: Advance/deposit/GST % never parsed as discount_pct
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Can I pay 50% advance for 10 chairs?",
        "Is 18% GST included?",
        "We can pay 30% deposit upfront",
        "50% upfront payment ok?",
        "70% balance before dispatch",
    ],
)
def test_gap03_non_discount_percentages_excluded(api_app, text: str) -> None:
    assert extract_discount_pct_from_text(text) is None
    client, SessionLocal = api_app
    phone = f"+91980000{abs(hash(text)) % 9000 + 1000}"

    r = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": f"g03-{abs(hash(text))}",
            "phone": phone,
            "sender_name": "Amit",
            "text": text,
        },
    )
    assert r.status_code == 200
    data = r.json()
    assert data["qualification"]["extracted_entities"].get("discount_pct") in (None, 0.0)
    with SessionLocal() as db:
        quotes = list(db.scalars(select(Quotation).where(Quotation.phone == phone)))
        for q in quotes:
            assert q.discount_pct <= Decimal("10.00")


def test_gap03_mixed_discount_and_advance_extracts_discount_only() -> None:
    assert (
        extract_discount_pct_from_text("Can I get 15% discount with 50% advance?")
        == pytest.approx(15.0)
    )


# ---------------------------------------------------------------------------
# GAP-04: WON guard strictly requires payment_verified is True
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra_payload",
    [
        {},
        {"payment_verified": None},
        {"payment_verified": False},
    ],
)
def test_gap04_won_rejects_missing_null_false_payment_verified(
    api_app, extra_payload: dict
) -> None:
    client, SessionLocal = api_app
    phone = "+919800001004"

    r = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": f"g04-seed-{len(extra_payload)}-{str(extra_payload)}",
            "phone": phone,
            "sender_name": "Meera",
            "text": "Need 10 ergonomic chairs",
        },
    )
    assert r.status_code == 200

    res = client.post(
        f"/api/v1/conversations/{phone}/resolve",
        json={"next_stage": "WON", "resolution_note": "Trying unverified", **extra_payload},
    )
    assert res.status_code == 400


# ---------------------------------------------------------------------------
# GAP-05: COUNTER <phone> <pct> regex ordering
# ---------------------------------------------------------------------------


def test_gap05_owner_counter_phone_pct_command(api_app) -> None:
    client, SessionLocal = api_app
    owner_phone = "+919900112233"
    customer_phone = "+919900001005"

    client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "g05-cust",
            "phone": customer_phone,
            "sender_name": "Vikram",
            "text": "Give me 18% discount on 15 standing desks",
        },
    )

    r_cmd = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "g05-owner",
            "phone": owner_phone,
            "text": f"COUNTER {customer_phone} 12%",
        },
    )
    assert r_cmd.status_code == 200
    body = r_cmd.json()
    assert body["owner_command"] is True
    assert body["command"] == "COUNTER"
    assert body["target_phone"] == customer_phone
    assert body["resolution"]["counter_discount_pct"] == pytest.approx(12.0)
    assert body["resolution"]["approved_quote_status"] == "ISSUED"


# ---------------------------------------------------------------------------
# GAP-06: Quote acceptance decoupled from payment-claim escalation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "accept_text",
    ["Yes", "Yes, confirm", "OK proceed", "Haan confirm"],
)
def test_gap06_quote_acceptance_marks_accepted_without_escalation(
    api_app, accept_text: str
) -> None:
    client, SessionLocal = api_app
    phone = f"+91980000{abs(hash(accept_text)) % 8999 + 1000}"

    r_quote = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": f"g06-q-{abs(hash(accept_text))}",
            "phone": phone,
            "sender_name": "Pooja",
            "text": "Send quote for 10 ergonomic chairs",
        },
    )
    assert r_quote.status_code == 200
    qid = r_quote.json()["business_action_result"]["quote_id"]

    r_acc = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": f"g06-a-{abs(hash(accept_text))}",
            "phone": phone,
            "sender_name": "Pooja",
            "text": accept_text,
        },
    )
    assert r_acc.status_code == 200
    data = r_acc.json()
    assert data["escalated"] is False
    assert data["contact"]["stage"] in (
        LeadStage.NEGOTIATION.value,
        LeadStage.QUOTATION_SENT.value,
    )
    assert data["contact"]["stage"] != LeadStage.WON.value
    assert data["business_action_result"]["action"] == "quote_accepted"
    assert "payment_url" in data["business_action_result"]
    assert "utr" in data["reply_text"].lower()

    with SessionLocal() as db:
        q = db.get(Quotation, qid)
        assert q is not None and q.status == "ACCEPTED"


# ---------------------------------------------------------------------------
# GAP-07 & GAP-14 (UI): Default notes and neutral quote badge styling
# ---------------------------------------------------------------------------


def test_gap07_and_gap14_ui_defaults_and_badge_colors() -> None:
    js = Path("app/static/app.js").read_text(encoding="utf-8")
    assert 'id="resolve-note-input" type="text" style="margin-top:8px;" value=""' in js
    assert '"Closed by owner"' in js
    assert '"Counter-offer by owner"' in js
    assert '"Approved by owner"' in js
    assert '["SUPERSEDED", "REJECTED", "EXPIRED", "CANCELLED"].includes(q.status)' in js
    assert '"badge-neutral"' in js


# ---------------------------------------------------------------------------
# GAP-08: Close all pending quotes on resolution & /tools/quotation escalation
# ---------------------------------------------------------------------------


def test_gap08_mark_lost_rejects_all_pending_quotes_and_tools_escalates(api_app) -> None:
    client, SessionLocal = api_app
    phone = "+919800001008"

    # Two pending quotes via /tools/quotation -> must escalate conversation & tag mirror
    q1 = client.post(
        "/api/v1/tools/quotation",
        json={
            "phone": phone,
            "sku": "AFS-CHR-001",
            "quantity": 10,
            "requested_discount_pct": 18,
        },
    )
    q2 = client.post(
        "/api/v1/tools/quotation",
        json={
            "phone": phone,
            "sku": "AFS-CHR-001",
            "quantity": 12,
            "requested_discount_pct": 20,
        },
    )
    assert q1.status_code == 200 and q1.json()["status"] == "PENDING_APPROVAL"
    assert q2.status_code == 200 and q2.json()["status"] == "PENDING_APPROVAL"

    with SessionLocal() as db:
        conv = db.scalar(select(Conversation).where(Conversation.phone == phone))
        assert conv is not None and conv.escalated is True

    r_lost = client.post(
        f"/api/v1/conversations/{phone}/resolve",
        json={"next_stage": "LOST", "resolution_note": "Buyer chose competitor"},
    )
    assert r_lost.status_code == 200
    assert r_lost.json()["escalated"] is False

    with SessionLocal() as db:
        q1_row = db.get(Quotation, q1.json()["quote_id"])
        q2_row = db.get(Quotation, q2.json()["quote_id"])
        assert q1_row is not None and q1_row.status == "REJECTED"
        assert q2_row is not None and q2_row.status == "REJECTED"


# ---------------------------------------------------------------------------
# GAP-09: Counter-offer double-click idempotency
# ---------------------------------------------------------------------------


def test_gap09_counter_offer_idempotent(api_app) -> None:
    client, SessionLocal = api_app
    phone = "+919800001009"

    client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "g09-1",
            "phone": phone,
            "sender_name": "Karan",
            "text": "Give me 18% discount on 15 standing desks",
        },
    )

    r1 = client.post(
        f"/api/v1/conversations/{phone}/resolve",
        json={
            "next_stage": "NEGOTIATION",
            "counter_discount_pct": 12,
            "resolution_note": "Best offer",
        },
    )
    assert r1.status_code == 200
    assert r1.json()["duplicate_ignored"] is False
    qid = r1.json()["approved_quote_id"]

    r2 = client.post(
        f"/api/v1/conversations/{phone}/resolve",
        json={
            "next_stage": "NEGOTIATION",
            "counter_discount_pct": 12,
            "resolution_note": "Best offer",
        },
    )
    assert r2.status_code == 200
    assert r2.json()["duplicate_ignored"] is True
    assert r2.json()["approved_quote_id"] == qid
    assert r2.json()["customer_notified"] is False

    with SessionLocal() as db:
        issued = list(
            db.scalars(
                select(Quotation).where(
                    Quotation.phone == phone, Quotation.status == "ISSUED"
                )
            )
        )
        assert len(issued) == 1
        wa_out = list(
            db.scalars(
                select(KippsOutbox).where(
                    KippsOutbox.phone == phone, KippsOutbox.channel == "whatsapp"
                )
            )
        )
        assert len(wa_out) == 1


# ---------------------------------------------------------------------------
# GAP-12: Delivery status skips escalated & avoids parallel step=0
# ---------------------------------------------------------------------------


def test_gap12_delivery_status_skips_escalated_and_reschedules_step1(api_app) -> None:
    _client, SessionLocal = api_app
    with SessionLocal() as db:
        kipps = MockKippsClient(db)
        fu_svc = FollowUpService(db=db, kipps_client=kipps)

        # Case A: Escalated conversation -> no nudge armed
        p_esc = "+919800001012"
        kipps.upsert_contact(KippsContact(phone=p_esc, name="Esc", stage=LeadStage.NEGOTIATION))
        db.add(
            Conversation(
                id="conv_g12_esc",
                phone=p_esc,
                stage=LeadStage.NEGOTIATION.value,
                language="en",
                messages_json="[]",
                trace_json="[]",
                escalated=True,
            )
        )
        db.commit()
        res_esc = fu_svc.handle_delivery_status(phone=p_esc, status="READ")
        assert res_esc["armed_followup"] is None

        # Case B: Pending steps 1-4 -> reschedule step 1, do NOT spawn step=0
        p_std = "+919800001013"
        kipps.upsert_contact(KippsContact(phone=p_std, name="Std", stage=LeadStage.QUOTATION_SENT))
        db.add(
            Conversation(
                id="conv_g12_std",
                phone=p_std,
                stage=LeadStage.QUOTATION_SENT.value,
                language="en",
                messages_json="[]",
                trace_json="[]",
                escalated=False,
            )
        )
        db.commit()
        fu_svc.schedule_sequence(
            phone=p_std,
            stage=LeadStage.QUOTATION_SENT,
            language="en",
            context={"customer_name": "Std", "product_name": "Chair"},
        )
        event_ts = datetime.now(timezone.utc) + timedelta(minutes=1)
        res_std = fu_svc.handle_delivery_status(
            phone=p_std,
            status="DELIVERED",
            timestamp=event_ts,
        )
        assert res_std["armed_followup"] is not None
        assert res_std["armed_followup"]["step_number"] == 1
        step0 = list(
            db.scalars(
                select(FollowUp).where(
                    FollowUp.phone == p_std, FollowUp.step_number == 0
                )
            )
        )
        assert step0 == []


# ---------------------------------------------------------------------------
# GAP-13: Terminal stages never escalated on missed_call / auto_lost; mock tag parity
# ---------------------------------------------------------------------------


def test_gap13_terminal_stage_not_escalated_on_voice_fail_and_auto_lost(api_app) -> None:
    _client, SessionLocal = api_app
    with SessionLocal() as db:
        kipps = MockKippsClient(db)
        fu_svc = FollowUpService(db=db, kipps_client=kipps)

        # Voice failure on LOST lead -> stays escalated=False
        p_lost = "+919800001014"
        kipps.upsert_contact(KippsContact(phone=p_lost, name="Lost", stage=LeadStage.LOST))
        db.add(
            Conversation(
                id="conv_g13_lost",
                phone=p_lost,
                stage=LeadStage.LOST.value,
                language="en",
                messages_json="[]",
                trace_json="[]",
                escalated=False,
            )
        )
        db.commit()
        v_lost = fu_svc.handle_voice_outcome(phone=p_lost, outcome="missed_call")
        assert v_lost["escalated"] is False
        assert v_lost["action"] == "terminal_stage_ignored"

        # Voice failure on active lead -> escalated=True + Needs Human Review tag in mock
        p_act = "+919800001015"
        kipps.upsert_contact(KippsContact(phone=p_act, name="Active", stage=LeadStage.QUOTATION_SENT))
        db.add(
            Conversation(
                id="conv_g13_act",
                phone=p_act,
                stage=LeadStage.QUOTATION_SENT.value,
                language="en",
                messages_json="[]",
                trace_json="[]",
                escalated=False,
            )
        )
        db.commit()
        v_act = fu_svc.handle_voice_outcome(phone=p_act, outcome="missed_call")
        assert v_act["escalated"] is True
        assert "Needs Human Review" in v_act["contact"]["tags"]

        # auto_lost leaves conv.escalated=False
        p_auto = "+919800001016"
        kipps.upsert_contact(KippsContact(phone=p_auto, name="Auto", stage=LeadStage.QUOTATION_SENT))
        old_ts = datetime.now(timezone.utc) - timedelta(days=5)
        db.add(
            Conversation(
                id="conv_g13_auto",
                phone=p_auto,
                stage=LeadStage.QUOTATION_SENT.value,
                language="en",
                messages_json=json.dumps([{"role": "user", "text": "Quote?", "timestamp": (old_ts - timedelta(hours=1)).isoformat()}]),
                trace_json="[]",
                escalated=False,
            )
        )
        db.commit()
        fu_svc.schedule_sequence(
            phone=p_auto,
            stage=LeadStage.QUOTATION_SENT,
            language="en",
            context={"customer_name": "Auto", "product_name": "Chair"},
        )
        for row in db.scalars(select(FollowUp).where(FollowUp.phone == p_auto)):
            row.created_at = old_ts
        db.commit()
        receipts = fu_svc.fast_forward_next(p_auto, steps=4)
        assert receipts[-1]["auto_lost"] is True
        assert receipts[-1]["stage"] == LeadStage.LOST.value
        conv_auto = db.get(Conversation, "conv_g13_auto")
        assert conv_auto is not None and conv_auto.escalated is False


# ---------------------------------------------------------------------------
# GAP-14 & GAP-15: Supersede prior ISSUED quotes & bulk discount floor
# ---------------------------------------------------------------------------


def test_gap14_and_gap15_supersede_prior_issued_and_bulk_floor(api_app) -> None:
    _client, SessionLocal = api_app
    with SessionLocal() as db:
        svc = BusinessActionsService(db)
        phone = "+919800001017"

        # GAP-15: 25 chairs qualifies for 8% bulk tier; requesting 5% still grants 8%
        q1 = svc.generate_quotation(
            phone=phone,
            sku="AFS-CHR-001",
            quantity=25,
            requested_discount_pct=5.0,
        )
        assert q1["discount_pct"] == Decimal("8.00")
        assert q1["status"] == "ISSUED"

        # GAP-14: Issuing a second quote supersedes the first ISSUED quote
        q2 = svc.generate_quotation(
            phone=phone,
            sku="AFS-CHR-001",
            quantity=30,
            requested_discount_pct=0.0,
        )
        assert q2["status"] == "ISSUED"

        q1_row = db.get(Quotation, q1["quote_id"])
        q2_row = db.get(Quotation, q2["quote_id"])
        assert q1_row is not None and q1_row.status == "SUPERSEDED"
        assert q2_row is not None and q2_row.status == "ISSUED"


# ---------------------------------------------------------------------------
# Qty + Price/Cost Enquiry -> Deterministic Quotation Promotion
# ---------------------------------------------------------------------------


def test_qty_plus_price_hinglish_enquiry_promotes_to_real_quotation(
    api_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client, SessionLocal = api_app
    with SessionLocal() as db:
        llm = LLMClient(settings=Settings(DATABASE_URL="sqlite:///:memory:", LLM_MODE="mock"))
        seen_sys_prompts: list[str] = []

        # Force LLM to return PRODUCT_ENQUIRY (reproducing the live screenshot miss)
        def fake_complete_json(sys_p: str, usr_p: str, response_model):
            return QualificationResult(
                language="hi_latn",
                intent=Intent.PRODUCT_ENQUIRY,
                extracted_entities={"product": "standing table", "quantity": 15},
                confidence=0.96,
                lead_score=55,
            )

        def fake_complete_text(sys_p: str, usr_p: str) -> str:
            seen_sys_prompts.append(sys_p)
            return "Formal quote ready."

        monkeypatch.setattr(llm, "complete_json", fake_complete_json)
        monkeypatch.setattr(llm, "complete_text", fake_complete_text)

        result = run_opspilot_turn(
            db=db,
            event=InboundMessageEvent(
                message_id="qty-price-hi-1",
                phone="+919800001020",
                sender_name="Chinmay",
                text="mujhe 15 standing table chaiye the, woh stock mai hai kya? aur kitna hoga uska?",
            ),
            send_via_kipps=False,
            llm_client=llm,
            settings=Settings(
                DATABASE_URL="sqlite:///:memory:",
                KIPPS_MODE="mock",
                LLM_MODE="mock",
                PUBLIC_BASE_URL="https://opspilot-382q.onrender.com",
                OPSPILOT_API_KEY="test-sign-key",
            ),
        )

        assert result["qualification"]["intent"] == Intent.BULK_PURCHASE.value
        bar = result["business_action_result"]
        assert bar["quote_id"].startswith("QT-")
        assert bar["sku"] == "AFS-DSK-002"
        assert bar["quantity"] == 15
        assert bar["pdf_url"].startswith(
            f"https://opspilot-382q.onrender.com/api/v1/quotations/{bar['quote_id']}/pdf?token="
        )
        assert "in_stock" in bar
        assert "available_stock" in bar
        assert "backorder_qty" in bar
        assert db.get(Quotation, bar["quote_id"]) is not None
        assert seen_sys_prompts
        assert "NEVER calculate subtotals, discounts, GST, or grand totals" in seen_sys_prompts[0]
        assert "balanced" in seen_sys_prompts[0]


def test_pure_stock_enquiry_without_qty_or_price_stays_inventory_lookup(
    api_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client, SessionLocal = api_app
    with SessionLocal() as db:
        llm = LLMClient(settings=Settings(DATABASE_URL="sqlite:///:memory:", LLM_MODE="mock"))

        def fake_complete_json(sys_p: str, usr_p: str, response_model):
            return QualificationResult(
                language="mr_latn",
                intent=Intent.PRODUCT_ENQUIRY,
                extracted_entities={"product": "conference table"},
                confidence=0.95,
                lead_score=50,
            )

        monkeypatch.setattr(llm, "complete_json", fake_complete_json)

        result = run_opspilot_turn(
            db=db,
            event=InboundMessageEvent(
                message_id="stock-only-mr-1",
                phone="+919800001021",
                sender_name="Sneha",
                text="conference table stock madhe aahe ka?",
            ),
            send_via_kipps=False,
            llm_client=llm,
            settings=Settings(DATABASE_URL="sqlite:///:memory:", KIPPS_MODE="mock", LLM_MODE="mock"),
        )

        assert result["qualification"]["intent"] == Intent.PRODUCT_ENQUIRY.value
        assert result["business_action_result"].get("action") == "inventory_lookup"
        assert "quote_id" not in result["business_action_result"]
        assert db.scalar(select(Quotation).where(Quotation.phone == "+919800001021")) is None
