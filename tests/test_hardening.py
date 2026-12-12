"""Phase 6.5 production hardening tests: persistent outbox, follow-up statuses, trust logic, GST PDF, and owner commands."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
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
from app.db.models import FollowUp, KippsOutbox, KippsUsageLog
import app.db.session as db_session_module
from app.db.session import get_engine, init_db
from app.graph.workflow import run_opspilot_turn
from app.integrations.kipps_client import LiveKippsClient, MockKippsClient
import app.main as main_module
from app.models.schemas import (
    FollowUpStatus,
    InboundMessageEvent,
    Intent,
    LeadStage,
    QualificationResult,
)
from app.services.business_actions import BusinessActionsService
from app.services.followup_service import FollowUpService
from app.services.llm_client import LLMClient


@pytest.fixture()
def isolated_app(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Provide a clean TestClient and SessionLocal WITHOUT monkeypatching get_kipps_client."""
    db_file = tmp_path / "hardening.db"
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
    monkeypatch.setenv("OWNER_PHONE", "+919999000011")

    get_settings.cache_clear()
    try:
        with TestClient(main_module.app) as client:
            yield client, TestingSessionLocal
    finally:
        get_settings.cache_clear()
        test_engine.dispose()


# ---------------------------------------------------------------------------
# 1. Persistent Outbox Across Separate MockKippsClient Instances & Dashboard
# ---------------------------------------------------------------------------


def test_persistent_kipps_outbox_survives_instances_and_appears_in_dashboard(
    isolated_app,
) -> None:
    client, SessionLocal = isolated_app

    with SessionLocal() as db1:
        k1 = MockKippsClient(db1)
        k1.send_whatsapp_message("+919876543210", "Persistent test message")

    # Separate session & new MockKippsClient instance still exposes outbox via /dashboard/overview
    overview_resp = client.get("/api/v1/dashboard/overview")
    assert overview_resp.status_code == 200
    outbox = overview_resp.json()["outbox"]
    assert len(outbox) == 1
    assert outbox[0]["channel"] == "whatsapp"
    assert outbox[0]["phone"] == "+919876543210"
    assert outbox[0]["text"] == "Persistent test message"

    # reset_demo_data clears kipps_outbox while preserving kipps_usage_log
    reset_resp = client.post("/api/v1/demo/reset")
    assert reset_resp.status_code == 200
    assert "kipps_outbox" in reset_resp.json()["cleared_tables"]

    with SessionLocal() as db2:
        assert db2.scalar(select(func.count(KippsOutbox.id))) == 0
        assert db2.scalar(select(func.count(KippsUsageLog.id))) >= 1


# ---------------------------------------------------------------------------
# 2. Honest Voice Follow-Up Statuses (SKIPPED / FAILED) & 24h Template Metadata
# ---------------------------------------------------------------------------


def test_voice_followup_disabled_or_failed_never_marked_sent_and_templates_tagged(
    isolated_app,
) -> None:
    _client, SessionLocal = isolated_app

    with SessionLocal() as db:
        mock_kipps = MockKippsClient(db)
        llm = LLMClient(settings=Settings(DATABASE_URL="sqlite:///:memory:", LLM_MODE="mock"))

        res = run_opspilot_turn(
            db=db,
            event=InboundMessageEvent(
                message_id="hard-fu-1",
                phone="9876543210",
                sender_name="Rohan",
                text="Need 15 ergonomic chairs.",
            ),
            kipps_client=mock_kipps,
            llm_client=llm,
        )
        followups = res["scheduled_followups"]
        assert len(followups) == 4
        assert followups[0]["requires_template"] is True
        assert followups[0]["template_name"] == "opspilot_quote_reminder_24h"
        assert followups[1]["requires_template"] is True
        assert followups[1]["template_name"] == "opspilot_offer_48h"
        assert followups[2]["requires_template"] is False
        assert followups[2]["template_name"] is None

        # Execute Step 1 -> WhatsApp outbox captures template metadata
        fu_svc = FollowUpService(db=db, kipps_client=mock_kipps)
        step1_receipt = fu_svc.execute_followup_job(followups[0]["id"])
        assert step1_receipt["status"] == FollowUpStatus.SENT.value
        assert step1_receipt["action_result"]["requires_template"] is True
        assert step1_receipt["action_result"]["template_name"] == "opspilot_quote_reminder_24h"

        # Case A: LiveKippsClient with KIPPS_VOICE_ENABLED=false -> SKIPPED (not SENT)
        disabled_live = LiveKippsClient(
            db,
            settings=Settings(
                DATABASE_URL="sqlite:///:memory:",
                KIPPS_MODE="live",
                KIPPS_VOICE_ENABLED=False,
            ),
        )
        fu_svc_disabled = FollowUpService(db=db, kipps_client=disabled_live)
        voice_row = db.get(FollowUp, followups[2]["id"])
        assert voice_row is not None
        skip_receipt = fu_svc_disabled.execute_followup_job(voice_row.id)
        assert skip_receipt["status"] == FollowUpStatus.SKIPPED.value
        assert skip_receipt["action_result"]["status"] == "voice_skipped"

        # Case B: LiveKippsClient with voice enabled but missing webhook URL -> FAILED (not SENT)
        voice_row.status = FollowUpStatus.PENDING.value
        db.commit()
        failing_live = LiveKippsClient(
            db,
            settings=Settings(
                DATABASE_URL="sqlite:///:memory:",
                KIPPS_MODE="live",
                KIPPS_VOICE_ENABLED=True,
                KIPPS_VOICE_WEBHOOK_URL="",
            ),
        )
        fu_svc_fail = FollowUpService(db=db, kipps_client=failing_live)
        fail_receipt = fu_svc_fail.execute_followup_job(voice_row.id)
        assert fail_receipt["status"] == FollowUpStatus.FAILED.value
        assert fail_receipt["action_result"]["status"] == "voice_failed"


# ---------------------------------------------------------------------------
# 3. String Entity Coercion ("25", "18%") & LLM Timeout Propagation
# ---------------------------------------------------------------------------


def test_string_entity_coercion_and_llm_timeout_passed(
    isolated_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client, SessionLocal = isolated_app
    seen_timeouts: list[Any] = []

    settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        LLM_MODE="live",
        LLM_MODELS="gemini/gemini-2.5-flash",
        LLM_TIMEOUT_SECONDS=15,
    )
    llm = LLMClient(settings=settings)

    def fake_completion(model: str, messages: list[dict[str, str]], **kwargs: Any):
        seen_timeouts.append(kwargs.get("timeout"))
        sys_msg = messages[0]["content"]
        if "JSON Schema" in sys_msg:
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "language": "en",
                                    "intent": "DISCOUNT_REQUEST",
                                    "extracted_entities": {
                                        "sku": "AFS-CHR-001",
                                        "quantity": "25 chairs",
                                        "discount_pct": "18%",
                                    },
                                    "priority": "HIGH",
                                    "confidence": 0.92,
                                    "lead_score": 88,
                                    "next_best_action": "Escalate discount",
                                }
                            )
                        }
                    }
                ]
            }
        return {"choices": [{"message": {"content": "Escalated quote reply."}}]}

    monkeypatch.setattr("litellm.completion", fake_completion)

    with SessionLocal() as db:
        kipps = MockKippsClient(db)
        res = run_opspilot_turn(
            db=db,
            event=InboundMessageEvent(
                message_id="hard-coerce-1",
                phone="9822110099",
                sender_name="Vikram",
                text="Give 18% off on 25 chairs",
            ),
            kipps_client=kipps,
            llm_client=llm,
            settings=settings,
        )

    assert seen_timeouts == [15, 15]
    assert res["business_action_result"]["quote_id"].startswith("QT-")
    assert res["business_action_result"]["quantity"] == 25
    assert res["business_action_result"]["discount_pct"] == pytest.approx(18.0)
    assert res["business_action_result"]["requires_approval"] is True
    assert res["escalated"] is True


# ---------------------------------------------------------------------------
# 4. Customer Payment Claim Never Self-Declares WON
# ---------------------------------------------------------------------------


def test_customer_payment_claim_escalates_and_never_sets_won(isolated_app) -> None:
    client, _SessionLocal = isolated_app

    resp = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "hard-payclaim-1",
            "phone": "9811223344",
            "sender_name": "Meera",
            "text": "I have paid ₹2,50,000 via UPI, please confirm my order",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["escalated"] is True
    assert data["contact"]["stage"] == LeadStage.NEGOTIATION.value
    assert data["contact"]["stage"] != LeadStage.WON.value
    assert "Payment Claimed - Verify" in data["contact"]["tags"]
    assert "requires owner verification" in (data["escalation_reason"] or "").lower()


# ---------------------------------------------------------------------------
# 5. Stock-Aware Quotations
# ---------------------------------------------------------------------------


def test_stock_aware_quotation_flags_backorder(isolated_app) -> None:
    _client, SessionLocal = isolated_app
    with SessionLocal() as db:
        svc = BusinessActionsService(db)

        in_stock_q = svc.generate_quotation("9876543210", "AFS-CAB-006", quantity=5)
        assert in_stock_q["in_stock"] is True
        assert in_stock_q["available_stock"] == 25
        assert in_stock_q["backorder_qty"] == 0
        assert in_stock_q["estimated_dispatch_days"] == 2
        assert in_stock_q["pdf_url"] == f"/api/v1/quotations/{in_stock_q['quote_id']}/pdf"

        backorder_q = svc.generate_quotation("9876543210", "AFS-CAB-006", quantity=500)
        assert backorder_q["in_stock"] is False
        assert backorder_q["available_stock"] == 25
        assert backorder_q["backorder_qty"] == 475
        assert backorder_q["estimated_dispatch_days"] == 4


# ---------------------------------------------------------------------------
# 6. Appointment Double-Booking Prevention
# ---------------------------------------------------------------------------


def test_appointment_double_booking_prevented(isolated_app) -> None:
    _client, SessionLocal = isolated_app
    with SessionLocal() as db:
        svc = BusinessActionsService(db)
        slot = svc.config.appointment_slots[0]

        first = svc.book_appointment("9876543210", slot, "Chair trial")
        assert first["status"] == "CONFIRMED"

        second = svc.book_appointment("9811122233", slot, "Desk trial")
        assert second["status"] == "slot_unavailable"
        assert second["requested_slot"] == slot
        assert slot not in second["available_slots"]
        assert len(second["available_slots"]) == len(svc.config.appointment_slots) - 1


# ---------------------------------------------------------------------------
# 7. Multi-Intent Execution & Multi-Turn History in compose_reply
# ---------------------------------------------------------------------------


def test_multi_intent_executes_both_actions_and_compose_reply_gets_history(
    isolated_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    _client, SessionLocal = isolated_app

    with SessionLocal() as db:
        kipps = MockKippsClient(db)
        llm = LLMClient(settings=Settings(DATABASE_URL="sqlite:///:memory:", LLM_MODE="mock"))

        # Turn 1: initial greeting/product message
        run_opspilot_turn(
            db=db,
            event=InboundMessageEvent(
                message_id="hard-multi-1",
                phone="9844001122",
                sender_name="Neha",
                text="Looking for standing desks for our Pune office.",
            ),
            kipps_client=kipps,
            llm_client=llm,
        )

        # Spy on compose_reply user_prompt in Turn 2
        captured_prompts: list[str] = []
        orig_complete_text = llm.complete_text

        def spy_complete_text(sys_p: str, usr_p: str) -> str:
            captured_prompts.append(usr_p)
            return orig_complete_text(sys_p, usr_p)

        monkeypatch.setattr(llm, "complete_text", spy_complete_text)

        # Turn 2: Multi-intent (quote + showroom visit)
        turn2 = run_opspilot_turn(
            db=db,
            event=InboundMessageEvent(
                message_id="hard-multi-2",
                phone="9844001122",
                sender_name="Neha",
                text="Quote for 12 standing desks and book a showroom visit tomorrow",
            ),
            kipps_client=kipps,
            llm_client=llm,
        )

        assert turn2["business_action_result"]["quote_id"].startswith("QT-")
        assert isinstance(turn2["business_action_result"].get("secondary_action_result"), dict)
        assert turn2["business_action_result"]["secondary_action_result"]["action"] == "appointment_slots_offered"
        assert any(a.startswith("quotation_generated:") for a in turn2["actions_taken"])
        assert "appointment_slots_offered" in turn2["actions_taken"]
        assert captured_prompts
        assert "Looking for standing desks for our Pune office." in captured_prompts[0]


# ---------------------------------------------------------------------------
# 8. Owner Notification on Resolution & Owner WhatsApp Commands
# ---------------------------------------------------------------------------


def test_resolve_notifies_customer_and_owner_whatsapp_commands_work(
    isolated_app,
) -> None:
    client, SessionLocal = isolated_app

    # Create escalated lead via 18% discount request
    cust_resp = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "hard-own-cust-1",
            "phone": "+919822334455",
            "sender_name": "Priya",
            "text": "Can you give me 18% discount on 15 ergonomic chairs?",
        },
    )
    assert cust_resp.status_code == 200
    assert cust_resp.json()["escalated"] is True

    # Owner sends APPROVE command via WhatsApp webhook
    approve_resp = client.post(
        "/api/v1/webhooks/kipps",
        json={
            "id": "hard-own-cmd-1",
            "from": "+919999000011",
            "text": "APPROVE 9822334455 Approved 15% special margin",
        },
    )
    assert approve_resp.status_code == 200
    app_data = approve_resp.json()
    assert app_data["owner_command"] is True
    assert app_data["stage"] == LeadStage.NEGOTIATION.value
    assert app_data["customer_notified"] is True

    # Owner sends WON command
    won_resp = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "hard-own-cmd-2",
            "phone": "9999000011",
            "text": "WON +919822334455 Payment verified in bank",
        },
    )
    assert won_resp.status_code == 200
    won_data = won_resp.json()
    assert won_data["owner_command"] is True
    assert won_data["stage"] == LeadStage.WON.value
    assert won_data["customer_notified"] is True

    # Verify customer received WhatsApp notifications in persistent outbox & transcript
    with SessionLocal() as db:
        wa_rows = list(
            db.scalars(
                select(KippsOutbox).where(
                    KippsOutbox.phone == "+919822334455",
                    KippsOutbox.channel == "whatsapp",
                )
            )
        )
        assert len(wa_rows) >= 2

    conv_data = client.get("/api/v1/conversations/9822334455").json()
    assert conv_data["stage"] == LeadStage.WON.value
    assert conv_data["escalated"] is False
    assert any(m.get("author") == "owner_resolution" for m in conv_data["messages"])


# ---------------------------------------------------------------------------
# 9. GST PDF Quotation Endpoint
# ---------------------------------------------------------------------------


def test_quotation_pdf_endpoint_returns_valid_pdf_and_404_on_missing(
    isolated_app,
) -> None:
    client, _SessionLocal = isolated_app

    ops_resp = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "hard-pdf-1",
            "phone": "9876511122",
            "sender_name": "Rajesh",
            "text": "Need 10 ergonomic chairs for Pune office.",
        },
    )
    assert ops_resp.status_code == 200
    quote_id = ops_resp.json()["business_action_result"]["quote_id"]
    pdf_url = ops_resp.json()["business_action_result"]["pdf_url"]
    assert pdf_url == f"/api/v1/quotations/{quote_id}/pdf"

    pdf_resp = client.get(pdf_url)
    assert pdf_resp.status_code == 200
    assert pdf_resp.headers["content-type"].startswith("application/pdf")
    assert pdf_resp.content.startswith(b"%PDF-")
    assert len(pdf_resp.content) > 500

    missing = client.get("/api/v1/quotations/QT-DOESNOTEXIST/pdf")
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# 10. Tighter AI Resolved Metric & Per-Phone Concurrency Lock
# ---------------------------------------------------------------------------


def test_ai_resolved_excludes_non_actioned_new_lead_and_per_phone_lock(
    isolated_app,
) -> None:
    client, SessionLocal = isolated_app

    # A vague support chat with mocked non-escalated GENERAL_SUPPORT in NEW_LEAD should NOT count as ai_resolved
    with SessionLocal() as db:
        kipps = MockKippsClient(db)

        class PassiveSupportLLM(LLMClient):
            def complete_json(self, system_prompt: str, user_prompt: str, response_model):
                if response_model is QualificationResult:
                    return QualificationResult(
                        language="en",
                        intent=Intent.GENERAL_SUPPORT,
                        confidence=0.85,
                        lead_score=20,
                        next_best_action="say_hi",
                        needs_escalation=False,
                    )
                return super().complete_json(system_prompt, user_prompt, response_model)

        res = run_opspilot_turn(
            db=db,
            event=InboundMessageEvent(
                message_id="hard-kpi-1",
                phone="9800001111",
                sender_name="Idle Chatter",
                text="Hello there",
            ),
            kipps_client=kipps,
            llm_client=PassiveSupportLLM(
                settings=Settings(DATABASE_URL="sqlite:///:memory:", LLM_MODE="mock")
            ),
        )
        assert res["contact"]["stage"] == LeadStage.NEW_LEAD.value
        assert res["actions_taken"] == []

    overview = client.get("/api/v1/dashboard/overview").json()
    assert overview["kpis"]["total_leads"] == 1
    assert overview["kpis"]["ai_resolved"] == 0

    # Concurrent messages on the same phone execute sequentially via per-phone lock
    def _send_turn(idx: int) -> dict[str, Any]:
        with SessionLocal() as thread_db:
            return run_opspilot_turn(
                db=thread_db,
                event=InboundMessageEvent(
                    message_id=f"hard-conc-{idx}",
                    phone="9800002222",
                    sender_name="Concurrent User",
                    text=f"Tell me about ergonomic chairs #{idx}",
                ),
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_send_turn, 1)
        f2 = pool.submit(_send_turn, 2)
        r1 = f1.result()
        r2 = f2.result()

    assert r1["duplicate_ignored"] is False
    assert r2["duplicate_ignored"] is False
    conv_after = client.get("/api/v1/conversations/9800002222").json()
    # Both turns (2 user + 2 assistant = 4 messages) preserved without overwrite race
    assert len(conv_after["messages"]) == 4
