"""Phase 3 tests: automated follow-up scheduling, demo fast-forward, run-due, and voice fallback."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings, get_settings
from app.db.models import Conversation, FollowUp
import app.db.session as db_session_module
from app.db.session import get_engine, init_db
from app.graph.workflow import run_opspilot_turn
from app.integrations.kipps_client import MockKippsClient
import app.main as main_module
from app.models.schemas import (
    FollowUpChannel,
    FollowUpStatus,
    InboundMessageEvent,
    LeadStage,
)
from app.services.llm_client import LLMClient


@pytest.fixture()
def db_session(tmp_path):
    """Provide an isolated SQLite Session bound to pytest tmp_path."""
    db_file = tmp_path / "test_phase3.db"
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
        DATABASE_URL=f"sqlite:///{tmp_path / 'test_phase3.db'}",
        KIPPS_MODE="mock",
        LLM_MODE="mock",
    )


@pytest.fixture()
def api_client(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Provide a TestClient backed by an isolated SQLite database and shared MockKippsClient."""
    db_file = tmp_path / "api_phase3.db"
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
            yield client, shared_outbox, TestingSessionLocal
    finally:
        get_settings.cache_clear()
        test_engine.dispose()


# ---------------------------------------------------------------------------
# 1. Bulk Quote Schedules 4-Step Sequence in Customer Language (EN + HI)
# ---------------------------------------------------------------------------


def test_bulk_quote_schedules_4_step_sequence_english_and_hindi(
    db_session, mock_settings: Settings
) -> None:
    kipps = MockKippsClient(db_session, settings=mock_settings)
    llm = LLMClient(settings=mock_settings)

    # English bulk quote
    en_res = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="fu-en-1",
            phone="9876543210",
            sender_name="Rohan",
            text="Need 20 ergonomic chairs, budget ₹2,50,000.",
        ),
        kipps_client=kipps,
        llm_client=llm,
        settings=mock_settings,
    )

    scheduled_en = en_res["scheduled_followups"]
    assert len(scheduled_en) == 4
    assert [s["step_number"] for s in scheduled_en] == [1, 2, 3, 4]
    assert [s["channel"] for s in scheduled_en] == [
        FollowUpChannel.WHATSAPP.value,
        FollowUpChannel.WHATSAPP.value,
        FollowUpChannel.VOICE.value,
        FollowUpChannel.OWNER_ALERT.value,
    ]
    t0 = datetime.fromisoformat(scheduled_en[0]["scheduled_for"])
    t1 = datetime.fromisoformat(scheduled_en[1]["scheduled_for"])
    t2 = datetime.fromisoformat(scheduled_en[2]["scheduled_for"])
    t3 = datetime.fromisoformat(scheduled_en[3]["scheduled_for"])
    assert (t1 - t0).total_seconds() == pytest.approx(24 * 3600, abs=10)
    assert (t2 - t0).total_seconds() == pytest.approx(48 * 3600, abs=10)
    assert (t3 - t0).total_seconds() == pytest.approx(52 * 3600, abs=10)
    assert en_res["kipps_agent_directives"]["next_followup_at"] == scheduled_en[0]["scheduled_for"]
    assert "followups_scheduled:4" in en_res["actions_taken"]

    # Hindi bulk quote
    hi_res = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="fu-hi-1",
            phone="9820011122",
            sender_name="Suresh",
            text="मुझे ऑफिस के लिए 15 कुर्सी चाहिए, भाव बताइए",
        ),
        kipps_client=kipps,
        llm_client=llm,
        settings=mock_settings,
    )

    scheduled_hi = hi_res["scheduled_followups"]
    assert len(scheduled_hi) == 4
    assert any("\u0900" <= ch <= "\u097f" for ch in scheduled_hi[0]["message_template"])
    assert any("\u0900" <= ch <= "\u097f" for ch in scheduled_hi[1]["message_template"])
    voice_ctx = json.loads(scheduled_hi[2]["message_template"])
    assert voice_ctx["language"] == "hi"


# ---------------------------------------------------------------------------
# 2. Event-Based Scheduling (Payment Link +12h & Appointment Booking)
# ---------------------------------------------------------------------------


def test_event_based_scheduling_payment_and_appointment(
    db_session, mock_settings: Settings
) -> None:
    kipps = MockKippsClient(db_session, settings=mock_settings)
    llm = LLMClient(settings=mock_settings)

    # Payment link for sample order AFS-ORD-1003 (+919765077889)
    pay_res = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="fu-pay-1",
            phone="9765077889",
            sender_name="Karan",
            text="Send me the UPI payment link please.",
        ),
        kipps_client=kipps,
        llm_client=llm,
        settings=mock_settings,
    )
    pay_fu = pay_res["scheduled_followups"]
    assert len(pay_fu) == 4
    t_pay_1 = datetime.fromisoformat(pay_fu[0]["scheduled_for"])
    t_pay_2 = datetime.fromisoformat(pay_fu[1]["scheduled_for"])
    # Step 1 is +12h, Step 2 is +48h -> 36h gap
    assert (t_pay_2 - t_pay_1).total_seconds() == pytest.approx(36 * 3600, abs=10)
    assert "payment" in pay_fu[0]["message_template"].lower()
    assert "https://pay.opspilot.local/upi/" in pay_fu[0]["message_template"]

    # Appointment booking for a new customer
    apt_res = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="fu-apt-1",
            phone="9850012345",
            sender_name="Neha",
            text="Book a showroom visit for 2026-12-12 11:00 IST.",
        ),
        kipps_client=kipps,
        llm_client=llm,
        settings=mock_settings,
    )
    apt_fu = apt_res["scheduled_followups"]
    assert len(apt_fu) == 4
    assert "2026-12-12 11:00 IST" in apt_fu[0]["message_template"]
    assert "appointment" in apt_fu[0]["message_template"].lower()


# ---------------------------------------------------------------------------
# 3. Customer Reply Cancels Previous PENDING Follow-Ups Before Rescheduling
# ---------------------------------------------------------------------------


def test_customer_reply_cancels_previous_pending_followups(
    db_session, mock_settings: Settings
) -> None:
    kipps = MockKippsClient(db_session, settings=mock_settings)
    llm = LLMClient(settings=mock_settings)

    turn1 = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="fu-cancel-1",
            phone="9811199988",
            sender_name="Amit",
            text="Tell me about ergonomic office chairs.",
        ),
        kipps_client=kipps,
        llm_client=llm,
        settings=mock_settings,
    )
    turn1_ids = {s["id"] for s in turn1["scheduled_followups"]}
    assert len(turn1_ids) == 4

    turn2 = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="fu-cancel-2",
            phone="9811199988",
            sender_name="Amit",
            text="Send quotation for 15 ergonomic chairs.",
        ),
        kipps_client=kipps,
        llm_client=llm,
        settings=mock_settings,
    )
    assert turn2["cancelled_followups_count"] == 4
    turn2_ids = {s["id"] for s in turn2["scheduled_followups"]}
    assert len(turn2_ids) == 4
    assert turn1_ids.isdisjoint(turn2_ids)

    all_rows = list(
        db_session.scalars(select(FollowUp).where(FollowUp.phone == "+919811199988"))
    )
    cancelled_rows = [r for r in all_rows if r.status == FollowUpStatus.CANCELLED.value]
    pending_rows = [r for r in all_rows if r.status == FollowUpStatus.PENDING.value]
    assert {r.id for r in cancelled_rows} == turn1_ids
    assert {r.id for r in pending_rows} == turn2_ids


# ---------------------------------------------------------------------------
# 4. Escalated Turn Cancels Pending & Schedules Zero Automated Follow-Ups
# ---------------------------------------------------------------------------


def test_escalated_turn_cancels_pending_and_schedules_zero_followups(
    db_session, mock_settings: Settings
) -> None:
    kipps = MockKippsClient(db_session, settings=mock_settings)
    llm = LLMClient(settings=mock_settings)

    turn1 = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="fu-esc-1",
            phone="9822098765",
            sender_name="Ananya",
            text="Show me ergonomic chairs.",
        ),
        kipps_client=kipps,
        llm_client=llm,
        settings=mock_settings,
    )
    assert len(turn1["scheduled_followups"]) == 4

    # Turn 2 triggers >10% discount escalation
    turn2 = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="fu-esc-2",
            phone="9822098765",
            sender_name="Ananya",
            text="Can you give me 18% discount on 15 ergonomic chairs?",
        ),
        kipps_client=kipps,
        llm_client=llm,
        settings=mock_settings,
    )
    assert turn2["escalated"] is True
    assert turn2["scheduled_followups"] == []
    assert turn2["kipps_agent_directives"]["next_followup_at"] is None

    pending = list(
        db_session.scalars(
            select(FollowUp).where(
                FollowUp.phone == "+919822098765",
                FollowUp.status == FollowUpStatus.PENDING.value,
            )
        )
    )
    assert pending == []


# ---------------------------------------------------------------------------
# 5. Demo Fast-Forward Steps 1 -> 2 -> 3 (Voice) -> 4 (Owner Alert)
# ---------------------------------------------------------------------------


def test_demo_fast_forward_steps_1_to_4(api_client) -> None:
    client, outbox, SessionLocal = api_client
    phone = "9900223344"

    proc = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "ff-msg-1",
            "phone": phone,
            "sender_name": "Deepak",
            "text": "Need 12 ergonomic chairs for our Pune office.",
        },
    )
    assert proc.status_code == 200
    assert len(proc.json()["scheduled_followups"]) == 4

    queue_resp = client.get("/api/v1/followups", params={"phone": phone, "status": "PENDING"})
    assert queue_resp.status_code == 200
    assert queue_resp.json()["count"] == 4

    # Step 1: WhatsApp reminder
    s1 = client.post(f"/api/v1/demo/fast-forward/{phone}")
    assert s1.status_code == 200
    s1_data = s1.json()
    assert s1_data["count"] == 1
    assert s1_data["executed"][0]["step_number"] == 1
    assert s1_data["executed"][0]["channel"] == FollowUpChannel.WHATSAPP.value
    assert s1_data["executed"][0]["remaining_pending"] == 3
    assert "Follow-up Sent (Step 1)" in s1_data["contact"]["tags"]
    assert any(m["channel"] == "whatsapp" for m in outbox)

    # Step 2: WhatsApp offer / stock-hold
    s2 = client.post(f"/api/v1/demo/fast-forward/{phone}")
    assert s2.status_code == 200
    s2_data = s2.json()
    assert s2_data["executed"][0]["step_number"] == 2
    assert s2_data["executed"][0]["channel"] == FollowUpChannel.WHATSAPP.value
    assert s2_data["executed"][0]["remaining_pending"] == 2
    assert "Follow-up Sent (Step 2)" in s2_data["contact"]["tags"]

    # Step 3: Kipps Voice Fallback
    s3 = client.post(f"/api/v1/demo/fast-forward/{phone}")
    assert s3.status_code == 200
    s3_data = s3.json()
    assert s3_data["executed"][0]["step_number"] == 3
    assert s3_data["executed"][0]["channel"] == FollowUpChannel.VOICE.value
    assert s3_data["executed"][0]["remaining_pending"] == 1
    assert "Voice Fallback Triggered" in s3_data["contact"]["tags"]
    assert any(m["channel"] == "voice" for m in outbox)

    # Step 4: Owner Alert -> auto-closes exhausted lead to LOST without contradictory escalated=True (GAP-13)
    s4 = client.post(f"/api/v1/demo/fast-forward/{phone}")
    assert s4.status_code == 200
    s4_data = s4.json()
    assert s4_data["executed"][0]["step_number"] == 4
    assert s4_data["executed"][0]["channel"] == FollowUpChannel.OWNER_ALERT.value
    assert s4_data["executed"][0]["status"] == FollowUpStatus.ESCALATED.value
    assert s4_data["executed"][0]["remaining_pending"] == 0
    assert s4_data["executed"][0]["auto_lost"] is True
    assert s4_data["executed"][0]["stage"] == LeadStage.LOST.value
    assert s4_data["contact"]["stage"] == LeadStage.LOST.value
    assert s4_data["escalated"] is False
    assert "Auto-Lost" in s4_data["contact"]["tags"]
    assert any(m["channel"] == "human_handoff" for m in outbox)

    with SessionLocal() as db:
        conv = db.scalar(select(Conversation).where(Conversation.phone == f"+91{phone}"))
        assert conv is not None and conv.escalated is False
        assert conv.stage == LeadStage.LOST.value


# ---------------------------------------------------------------------------
# 6. POST /api/v1/followups/run-due Executes Only Due Jobs
# ---------------------------------------------------------------------------


def test_run_due_followups_executes_only_due_jobs(api_client) -> None:
    client, outbox, SessionLocal = api_client
    phone = "9911223344"

    proc = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "due-msg-1",
            "phone": phone,
            "sender_name": "Kavita",
            "text": "Need 10 ergonomic chairs.",
        },
    )
    assert proc.status_code == 200

    # Set Step 1 to the past, leave Steps 2-4 in the future
    past_time = datetime.now(timezone.utc) - timedelta(minutes=5)
    with SessionLocal() as db:
        step1 = db.scalar(
            select(FollowUp).where(
                FollowUp.phone == f"+91{phone}",
                FollowUp.step_number == 1,
            )
        )
        assert step1 is not None
        step1.scheduled_for = past_time
        db.commit()

    run_resp = client.post("/api/v1/followups/run-due")
    assert run_resp.status_code == 200
    run_data = run_resp.json()
    assert run_data["count"] == 1
    assert run_data["executed"][0]["step_number"] == 1
    assert run_data["executed"][0]["remaining_pending"] == 3
    assert len([m for m in outbox if m["channel"] == "whatsapp"]) == 1

    # Calling again immediately does nothing (Steps 2-4 still in future)
    run_again = client.post("/api/v1/followups/run-due")
    assert run_again.status_code == 200
    assert run_again.json()["count"] == 0


# ---------------------------------------------------------------------------
# 7. Voice Outcome Webhook (success vs missed_call)
# ---------------------------------------------------------------------------


def test_voice_outcome_webhook_success_and_missed_call(api_client) -> None:
    client, outbox, _SessionLocal = api_client

    # Case A: success -> cancels Step 4 owner alert, tags Voice Re-engaged, stage NEGOTIATION
    phone_ok = "9833112233"
    client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "vo-ok-1",
            "phone": phone_ok,
            "sender_name": "Rahul",
            "text": "Need 15 ergonomic chairs.",
        },
    )
    # Fast-forward Steps 1..3 so Step 4 (OWNER_ALERT) remains pending
    client.post(f"/api/v1/demo/fast-forward/{phone_ok}?steps=3")

    ok_resp = client.post(
        "/api/v1/webhooks/kipps/voice-outcome",
        json={
            "phone": phone_ok,
            "outcome": "success",
            "transcript": "Customer asked to share final delivery schedule.",
            "call_id": "call_ok_101",
        },
    )
    assert ok_resp.status_code == 200
    ok_data = ok_resp.json()
    assert ok_data["stage"] == LeadStage.NEGOTIATION.value
    assert ok_data["cancelled_followups"] == 1
    assert ok_data["escalated"] is False
    assert "Voice Re-engaged" in ok_data["contact"]["tags"]

    rem_ok = client.get("/api/v1/followups", params={"phone": phone_ok, "status": "PENDING"})
    assert rem_ok.json()["count"] == 0

    # Case B: missed_call -> tags Voice Unanswered, triggers handoff_to_human, sets escalated=True
    phone_miss = "9833445566"
    client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "vo-miss-1",
            "phone": phone_miss,
            "sender_name": "Pooja",
            "text": "Need 10 ergonomic chairs.",
        },
    )
    client.post(f"/api/v1/demo/fast-forward/{phone_miss}?steps=3")

    handoffs_before = len([m for m in outbox if m["channel"] == "human_handoff"])
    miss_resp = client.post(
        "/api/v1/webhooks/kipps/voice-outcome",
        json={
            "to": phone_miss,
            "call_status": "missed_call",
            "call_id": "call_miss_202",
        },
    )
    assert miss_resp.status_code == 200
    miss_data = miss_resp.json()
    assert miss_data["escalated"] is True
    assert miss_data["cancelled_followups"] == 1
    assert "Voice Unanswered" in miss_data["contact"]["tags"]

    handoffs_after = len([m for m in outbox if m["channel"] == "human_handoff"])
    assert handoffs_after == handoffs_before + 1

    conv_resp = client.get(f"/api/v1/conversations/{phone_miss}")
    assert conv_resp.status_code == 200
    assert conv_resp.json()["escalated"] is True
