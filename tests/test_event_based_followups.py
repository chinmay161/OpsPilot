"""Unit tests for Item 4: Delivery-status webhook & event-based silent-buyer nudges."""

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

from app.core.config import get_settings
from app.db.models import Conversation, FollowUp, KippsOutbox
import app.db.session as db_session_module
from app.db.session import get_engine, init_db
from app.integrations.kipps_client import MockKippsClient
import app.main as main_module
from app.models.schemas import FollowUpChannel, FollowUpStatus


@pytest.fixture()
def api_app(tmp_path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "event_followups.db"
    test_engine = get_engine(f"sqlite:///{db_file}")
    init_db(target_engine=test_engine)
    TestingSessionLocal = sessionmaker(
        bind=test_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )
    shared_outbox: list[dict[str, Any]] = []

    class SharedMockClient(MockKippsClient):
        def __init__(self, db, settings=None) -> None:
            super().__init__(db, settings=settings)
            self.outbox = shared_outbox

    monkeypatch.setattr(db_session_module, "engine", test_engine)
    monkeypatch.setattr(db_session_module, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(
        main_module, "init_db", lambda: init_db(target_engine=test_engine)
    )
    monkeypatch.setattr(
        "app.api.routes.get_kipps_client",
        lambda db, settings=None: SharedMockClient(db, settings=settings),
    )
    get_settings.cache_clear()
    try:
        with TestClient(main_module.app) as client:
            yield client, shared_outbox, TestingSessionLocal
    finally:
        get_settings.cache_clear()
        test_engine.dispose()


def _seed_quote_turn(client: TestClient, phone: str, message_id: str) -> str:
    resp = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": message_id,
            "phone": phone,
            "sender_name": "Priya",
            "text": "Send me a quote for 15 standing desks",
        },
    )
    assert resp.status_code == 200
    return resp.json()["business_action_result"]["quote_id"]


def test_delivered_and_read_arm_single_nudge_and_fast_forward_fires_it(
    api_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, outbox, SessionLocal = api_app
    monkeypatch.setenv("OPSPILOT_API_KEY", "dlv-secret")
    monkeypatch.setenv("SILENT_AFTER_DELIVERY_HOURS", "4")
    get_settings.cache_clear()

    phone = "+919877001122"
    # Authenticate ops/process with X-OpsPilot-Key
    r_seed = client.post(
        "/api/v1/ops/process",
        headers={"X-OpsPilot-Key": "dlv-secret"},
        json={
            "message_id": "ev-seed-1",
            "phone": phone,
            "sender_name": "Priya",
            "text": "Send me a quote for 15 standing desks",
        },
    )
    assert r_seed.status_code == 200
    quote_id = r_seed.json()["business_action_result"]["quote_id"]

    # Unauthorized webhook call -> 401
    assert (
        client.post(
            "/api/v1/webhooks/delivery-status",
            json={"phone": phone, "status": "delivered"},
        ).status_code
        == 401
    )

    event_time = datetime.now(timezone.utc) + timedelta(minutes=1)

    # 1. DELIVERED event via ?token= query auth arms silent-buyer nudge (+4h)
    r_dlv = client.post(
        "/api/v1/webhooks/delivery-status?token=dlv-secret",
        json={
            "phone_number": phone,
            "status": "delivered",
            "quote_id": quote_id,
            "timestamp": event_time.isoformat(),
        },
    )
    assert r_dlv.status_code == 200
    dlv_data = r_dlv.json()
    assert dlv_data["delivery_status"] == "DELIVERED"
    assert dlv_data["armed_followup"] is not None
    # GAP-12: Reschedules existing pending Step 1 instead of spawning parallel step=0 nudge
    assert dlv_data["armed_followup"]["step_number"] == 1
    assert dlv_data["armed_followup"]["delivery_status"] == "DELIVERED"
    assert dlv_data["armed_followup"]["delivered_at"] is not None
    assert "[Delivery Event -> DELIVERED] Rescheduled follow-up step 1 to +4h" in dlv_data["audit_note"]

    # 2. Duplicate DELIVERED + READ events do NOT spawn duplicate nudge tasks
    r_dlv_dup = client.post(
        "/api/v1/webhooks/delivery-status?api_key=dlv-secret",
        json={
            "phone": phone,
            "event": "delivered",
            "timestamp": (event_time + timedelta(minutes=2)).isoformat(),
        },
    )
    assert r_dlv_dup.status_code == 200
    assert r_dlv_dup.json()["armed_followup"] is None

    r_read = client.post(
        "/api/v1/webhooks/delivery-status",
        headers={"X-OpsPilot-Key": "dlv-secret"},
        json={
            "phone": phone,
            "whatsapp_message_status": {
                "delivery_status": "read",
                "created_at": (event_time + timedelta(minutes=5)).isoformat(),
            },
        },
    )
    assert r_read.status_code == 200
    assert r_read.json()["delivery_status"] == "READ"
    assert r_read.json()["armed_followup"] is None

    # Late duplicate DELIVERED must NOT downgrade READ back to DELIVERED
    client.post(
        "/api/v1/webhooks/delivery-status",
        headers={"X-OpsPilot-Key": "dlv-secret"},
        json={"phone": phone, "status": "delivered"},
    )

    with SessionLocal() as db:
        step0 = list(
            db.scalars(
                select(FollowUp).where(
                    FollowUp.phone == phone,
                    FollowUp.step_number == 0,
                )
            )
        )
        assert step0 == []
        step1 = db.scalar(
            select(FollowUp).where(
                FollowUp.phone == phone,
                FollowUp.step_number == 1,
            )
        )
        assert step1 is not None
        assert step1.delivery_status == "READ"
        assert step1.read_at is not None
        conv = db.scalar(select(Conversation).where(Conversation.phone == phone))
        assert conv is not None
        msgs = json.loads(conv.messages_json)
        assert any(
            "[Delivery Event -> DELIVERED] Rescheduled follow-up step 1" in str(m.get("text"))
            for m in msgs
        )

    # 3. Advancing past +4h fires the rescheduled Step 1 follow-up!
    r_due_early = client.post(
        "/api/v1/followups/run-due",
        headers={"X-OpsPilot-Key": "dlv-secret"},
        json={"now": (event_time + timedelta(hours=3)).isoformat()},
    )
    assert r_due_early.status_code == 200
    assert r_due_early.json()["count"] == 0

    r_due_after = client.post(
        "/api/v1/followups/run-due",
        headers={"X-OpsPilot-Key": "dlv-secret"},
        json={"now": (event_time + timedelta(hours=4, minutes=1)).isoformat()},
    )
    assert r_due_after.status_code == 200
    assert r_due_after.json()["count"] == 1
    assert r_due_after.json()["executed"][0]["step_number"] == 1


def test_replied_event_cancels_armed_nudge_and_increments_followup_recovery(
    api_app,
) -> None:
    client, _outbox, SessionLocal = api_app
    phone = "+919877003344"
    _seed_quote_turn(client, phone, "ev-reply-1")

    r_dlv = client.post(
        "/api/v1/webhooks/delivery-status",
        json={"phone": phone, "status": "delivered"},
    )
    assert r_dlv.status_code == 200
    assert r_dlv.json()["armed_followup"] is not None

    r_rep = client.post(
        "/api/v1/webhooks/delivery-status",
        json={"phone": phone, "status": "replied"},
    )
    assert r_rep.status_code == 200
    rep_data = r_rep.json()
    assert rep_data["delivery_status"] == "REPLIED"
    # GAP-12: Cancels the 4 standard follow-ups (no parallel step=0 row spawned)
    assert rep_data["cancelled_followups"] == 4

    with SessionLocal() as db:
        pending = list(
            db.scalars(
                select(FollowUp).where(
                    FollowUp.phone == phone,
                    FollowUp.status == FollowUpStatus.PENDING.value,
                )
            )
        )
        assert pending == []

    ov = client.get("/api/v1/dashboard/overview")
    assert ov.status_code == 200
    rec = ov.json()["metrics"]["followup_recovery"]
    assert rec["followed_up_contacts"] == 1
    assert rec["recovered_contacts"] == 1
    assert rec["recovery_rate_pct"] == pytest.approx(100.0)


def test_failed_event_records_outbox_and_queues_fallback(
    api_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _outbox, SessionLocal = api_app

    # A. Voice disabled -> queues OWNER_ALERT fallback
    phone_a = "+919877005566"
    quote_a = _seed_quote_turn(client, phone_a, "ev-fail-1")
    r_fail_a = client.post(
        "/api/v1/webhooks/delivery-status",
        json={
            "phone": phone_a,
            "delivery_status": "delivery_failed",
            "quote_id": quote_a,
            "error_message": "Number not registered on WhatsApp",
        },
    )
    assert r_fail_a.status_code == 200
    fa_data = r_fail_a.json()
    assert fa_data["delivery_status"] == "FAILED"
    assert fa_data["fallback_followup"] is not None
    assert fa_data["fallback_followup"]["channel"] == FollowUpChannel.OWNER_ALERT.value

    # B. Voice enabled -> queues VOICE fallback
    monkeypatch.setenv("KIPPS_VOICE_ENABLED", "true")
    get_settings.cache_clear()
    phone_b = "+919877007788"
    quote_b = _seed_quote_turn(client, phone_b, "ev-fail-2")
    r_fail_b = client.post(
        "/api/v1/webhooks/delivery-status",
        json={
            "phone": phone_b,
            "status": "FAILED",
            "quote_id": quote_b,
            "error_message": "Meta error 131026",
        },
    )
    assert r_fail_b.status_code == 200
    fb_data = r_fail_b.json()
    assert fb_data["fallback_followup"] is not None
    assert fb_data["fallback_followup"]["channel"] == FollowUpChannel.VOICE.value

    with SessionLocal() as db:
        ob_rows = list(db.scalars(select(KippsOutbox).where(KippsOutbox.phone == phone_a)))
        assert ob_rows
        payload = json.loads(ob_rows[-1].payload_json)
        assert payload["delivery_status"] == "FAILED"
        assert "Number not registered" in payload["error_message"]


def test_followup_queue_ui_renders_delivery_status_pills() -> None:
    js = Path("app/static/app.js").read_text(encoding="utf-8")
    assert "fu.delivery_status" in js
    assert "delivery-pill" in js
    assert "Silent Nudge" in js


def test_extract_campaign_uuid_from_webhook_urls() -> None:
    from app.core.config import Settings
    from app.integrations.kipps_client import (
        extract_campaign_uuid_from_webhook_url,
        resolve_status_campaign_uuids,
    )

    fu_uuid = "11111111-2222-3333-4444-555555555555"
    ho_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    extra_uuid = "99999999-8888-7777-6666-555555555555"

    fu_url = f"https://backend.kipps.ai/campaign/webhook/{fu_uuid}/inbound/"
    ho_url = f"https://backend.kipps.ai/campaign/webhook/{ho_uuid}/node_1/inbound/"

    assert extract_campaign_uuid_from_webhook_url(fu_url) == fu_uuid
    assert extract_campaign_uuid_from_webhook_url(ho_url) == ho_uuid
    assert extract_campaign_uuid_from_webhook_url("https://hooks.example.com/other") is None
    assert extract_campaign_uuid_from_webhook_url("") is None

    settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        KIPPS_FOLLOWUP_WEBHOOK_URL=fu_url,
        KIPPS_HANDOFF_CAMPAIGN_WEBHOOK_URL=ho_url,
        KIPPS_STATUS_CAMPAIGN_UUIDS=f"{fu_uuid}, {extra_uuid}",
    )
    assert resolve_status_campaign_uuids(settings) == [fu_uuid, ho_uuid, extra_uuid]
    assert resolve_status_campaign_uuids(settings, explicit_uuids=[extra_uuid]) == [extra_uuid]


def test_poll_kipps_whatsapp_status_outbox_mirror_unmatched_and_500(api_app) -> None:
    import httpx
    from app.core.config import Settings
    from app.db.models import ContactMirror
    from app.integrations.kipps_client import LiveKippsClient
    from app.models.schemas import KippsContact, LeadStage
    from app.services.followup_service import FollowUpService

    client, _outbox, SessionLocal = api_app

    phone_read = "+919877110001"
    phone_reply = "+919877110002"
    phone_fail = "+919877110003"
    for idx, ph in enumerate((phone_read, phone_reply, phone_fail), start=1):
        _seed_quote_turn(client, ph, f"poll-seed-{idx}")

    # Arm a DELIVERED nudge on phone_read first to verify READ upgrades without duplicating
    client.post(
        "/api/v1/webhooks/delivery-status",
        json={
            "phone": phone_read,
            "status": "delivered",
            "timestamp": (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(),
        },
    )

    uuid_outbox = "10000000-0000-0000-0000-000000000001"
    uuid_mirror = "20000000-0000-0000-0000-000000000002"
    uuid_fail = "30000000-0000-0000-0000-000000000003"
    uuid_unknown = "40000000-0000-0000-0000-000000000004"
    camp_ok = "camp-ok-11111111-2222-3333-4444-555555555555"
    camp_err = "camp-err-99999999-8888-7777-6666-555555555555"

    with SessionLocal() as db:
        # 1. phone_read mapped via KippsOutbox response metadata (lead_id / uuid)
        db.add(
            KippsOutbox(
                mode="live",
                channel="whatsapp",
                phone=phone_read,
                payload_json=json.dumps(
                    {"phone": phone_read, "response_ids": {"lead_id": uuid_outbox}}
                ),
            )
        )
        # 2. phone_reply mapped via ContactMirror.kipps_contact_id
        m_reply = db.get(ContactMirror, phone_reply)
        assert m_reply is not None
        m_reply.kipps_contact_id = uuid_mirror
        # 3. phone_fail mapped via KippsOutbox top-level uuid
        db.add(
            KippsOutbox(
                mode="live",
                channel="whatsapp",
                phone=phone_fail,
                payload_json=json.dumps({"phone": phone_fail, "uuid": uuid_fail}),
            )
        )
        db.commit()

        now_iso = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if f"/campaign/whatsapp-status/{camp_ok}/" in url:
                return httpx.Response(
                    200,
                    json=[
                        {
                            "uuid": uuid_outbox,
                            "whatsapp_message_status": {
                                "delivery_status": "read",
                                "created_at": now_iso,
                                "error_message": None,
                            },
                        },
                        {
                            "uuid": uuid_mirror,
                            "whatsapp_message_status": {
                                "delivery_status": "replied",
                                "created_at": now_iso,
                                "error_message": None,
                            },
                        },
                        {
                            "uuid": uuid_fail,
                            "whatsapp_message_status": {
                                "delivery_status": "delivery_failed",
                                "created_at": now_iso,
                                "error_message": "User opted out",
                            },
                        },
                        {
                            "uuid": uuid_unknown,
                            "whatsapp_message_status": {
                                "delivery_status": "read",
                                "created_at": now_iso,
                                "error_message": None,
                            },
                        },
                    ],
                )
            if f"/campaign/whatsapp-status/{camp_err}/" in url:
                return httpx.Response(500, text="Internal Server Error")
            if f"/api/v1/contacts/contacts/{uuid_unknown}/" in url:
                return httpx.Response(404, text="Not found")
            return httpx.Response(200, json={"results": []})

        live_settings = Settings(
            DATABASE_URL="sqlite:///:memory:",
            KIPPS_MODE="live",
            KIPPS_API_KEY="poll-key",
            KIPPS_VOICE_ENABLED=False,
        )
        live = LiveKippsClient(
            db,
            settings=live_settings,
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        svc = FollowUpService(db=db, kipps_client=live)
        summary = svc.sync_kipps_delivery_statuses(
            kipps_client=live,
            settings=live_settings,
            campaign_uuids=[camp_ok, camp_err],
        )

        assert summary["mode"] == "live"
        assert summary["campaigns_polled"] == [camp_ok, camp_err]
        assert summary["records_seen"] == 4
        assert summary["processed"] == 3
        assert summary["read_events"] == 1
        assert summary["replied_events"] == 1
        assert summary["failed_events"] == 1
        assert summary["unmatched"] == 1
        assert len(summary["errors"]) == 1
        assert summary["errors"][0]["campaign_uuid"] == camp_err

        # GAP-12: READ upgraded Step 1 without spawning a parallel step=0 nudge
        step0_rows = list(
            db.scalars(
                select(FollowUp).where(
                    FollowUp.phone == phone_read,
                    FollowUp.step_number == 0,
                )
            )
        )
        assert step0_rows == []
        read_step1 = db.scalar(
            select(FollowUp).where(
                FollowUp.phone == phone_read,
                FollowUp.step_number == 1,
            )
        )
        assert read_step1 is not None
        assert read_step1.delivery_status == "READ"

        # REPLIED cancelled all pending follow-ups for phone_reply
        reply_pending = list(
            db.scalars(
                select(FollowUp).where(
                    FollowUp.phone == phone_reply,
                    FollowUp.status == FollowUpStatus.PENDING.value,
                )
            )
        )
        assert reply_pending == []

        # delivery_failed queued OWNER_ALERT fallback for phone_fail
        fail_fb = db.scalar(
            select(FollowUp).where(
                FollowUp.phone == phone_fail,
                FollowUp.template_name == "opspilot_delivery_failure_fallback",
            )
        )
        assert fail_fb is not None
        assert fail_fb.channel == FollowUpChannel.OWNER_ALERT.value


def test_sync_delivery_status_endpoint_auth_and_ui_button(
    api_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _outbox, _SessionLocal = api_app
    monkeypatch.setenv("OPSPILOT_API_KEY", "sync-secret")
    monkeypatch.setenv(
        "KIPPS_FOLLOWUP_WEBHOOK_URL",
        "https://backend.kipps.ai/campaign/webhook/11111111-2222-3333-4444-555555555555/inbound/",
    )
    get_settings.cache_clear()

    assert client.post("/api/v1/followups/sync-delivery-status").status_code == 401
    resp = client.post(
        "/api/v1/followups/sync-delivery-status",
        headers={"X-OpsPilot-Key": "sync-secret"},
        json={},
    )
    assert resp.status_code == 200
    data = resp.json()
    for key in (
        "mode",
        "campaigns_polled",
        "records_seen",
        "processed",
        "read_events",
        "replied_events",
        "failed_events",
        "unmatched",
        "errors",
    ):
        assert key in data
    assert data["campaigns_polled"] == ["11111111-2222-3333-4444-555555555555"]

    html = Path("app/static/index.html").read_text(encoding="utf-8")
    js = Path("app/static/app.js").read_text(encoding="utf-8")
    assert 'id="btn-sync-delivery-status"' in html
    assert "btn-sync-delivery-status" in js
    assert "/api/v1/followups/sync-delivery-status" in js


def test_language_eval_overall_row_prints_aggregated_script_compliance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import evals.run_language_eval as lang_eval_mod

    class FakeLLM:
        def __init__(self, settings=None) -> None:
            pass

        def complete_text(self, sys_prompt: str, user_prompt: str) -> str:
            if "Target language: hi\n" in user_prompt or "Target language: mr\n" in user_prompt:
                return "नमस्ते"
            return "Hello in Latin script"

    monkeypatch.setattr(lang_eval_mod, "LLMClient", FakeLLM)
    summary = lang_eval_mod.run_language_eval(report_path=None, live_llm=True)
    md = summary["markdown"]
    assert "| **OVERALL** | **45** | **45** | **100.0%** | **45/45 (100.0%)** |" in md

