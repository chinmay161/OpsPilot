"""Phase 7 tests: Kipps OpenAPI v1 Contacts REST, Organizations, PhoneCall enums, and CRM bootstrap."""

from __future__ import annotations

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
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings, get_settings
from app.db.models import ContactMirror, Conversation, FollowUp
import app.db.session as db_session_module
from app.db.session import get_engine, init_db
from app.integrations.kipps_client import LiveKippsClient, MockKippsClient
import app.main as main_module
from app.models.schemas import (
    ConversationSummary,
    FollowUpStatus,
    Intent,
    KippsContact,
    LeadStage,
    Priority,
)
from scripts.bootstrap_kipps_crm import (
    REQUIRED_CUSTOM_FIELDS,
    REQUIRED_TAGS,
    bootstrap_kipps_crm,
)


@pytest.fixture()
def db_session(tmp_path):
    db_file = tmp_path / "test_phase7.db"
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
def api_client(tmp_path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "api_phase7.db"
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

    class SharedMockClient(MockKippsClient):
        def __init__(self, db, settings=None) -> None:
            super().__init__(db, settings=settings)
            self.outbox = shared_outbox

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


def _live_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "DATABASE_URL": "sqlite:///:memory:",
        "KIPPS_MODE": "live",
        "LLM_MODE": "mock",
        "KIPPS_API_BASE_URL": "https://backend.kipps.ai",
        "KIPPS_API_KEY": "kipps-v1-key",
        "KIPPS_MAX_DAILY_LIVE_CALLS": 50,
    }
    defaults.update(overrides)
    return Settings(**defaults)


# ---------------------------------------------------------------------------
# 1. Credential Verification + Real Credit Balance (/tenant/organizations/)
# ---------------------------------------------------------------------------


def test_verify_credentials_organizations_success_and_error(db_session) -> None:
    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert str(request.url) == "https://backend.kipps.ai/tenant/organizations/"
        assert request.headers["authorization"] == "Api-Key kipps-v1-key"
        return httpx.Response(
            200,
            json=[
                {
                    "id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                    "name": "Apex Furniture Org",
                    "available_credits": "842.50",
                    "can_use_own_api_key": True,
                    "whatsapp_integration_allowed": "true",
                    "plan_name": "Growth",
                }
            ],
        )

    client_ok = LiveKippsClient(
        db_session,
        settings=_live_settings(),
        http_client=httpx.Client(transport=httpx.MockTransport(ok_handler)),
    )
    res_ok = client_ok.verify_credentials()
    assert res_ok == {
        "valid": True,
        "organization_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "organization_name": "Apex Furniture Org",
        "available_credits": "842.50",
        "can_use_own_api_key": True,
        "whatsapp_integration_allowed": "true",
        "plan_name": "Growth",
    }

    def err_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "Invalid Api-Key"})

    client_err = LiveKippsClient(
        db_session,
        settings=_live_settings(),
        http_client=httpx.Client(transport=httpx.MockTransport(err_handler)),
    )
    res_err = client_err.verify_credentials()
    assert res_err["valid"] is False
    assert "401" in res_err["error"]


# ---------------------------------------------------------------------------
# 2. Two-Way Contact Read Hydrates Remote Kipps Contact into contacts_mirror
# ---------------------------------------------------------------------------


def test_get_contact_by_phone_hydrates_remote_contact_and_fails_open(db_session) -> None:
    remote_uuid = "12345678-1234-5678-1234-567812345678"
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "count": 1,
                "results": [
                    {
                        "id": remote_uuid,
                        "first_name": "Vikram",
                        "last_name": "Joshi",
                        "phone_number": "+919822001122",
                        "tags": [
                            {"id": "t1", "name": "Hot Lead"},
                            {"id": "t2", "name": "Bulk Order"},
                        ],
                        "custom_fields": {
                            "lead_stage": "QUOTATION_SENT",
                            "lead_score": 88,
                            "priority": "HIGH",
                            "budget_inr": 175000,
                            "interested_product": "Apex ErgoPro Mesh Office Chair",
                            "city": "Pune",
                            "business_name": "Joshi CoWork",
                        },
                    }
                ],
            },
        )

    client = LiveKippsClient(
        db_session,
        settings=_live_settings(),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    loaded = client.get_contact_by_phone("9822001122")
    assert loaded is not None
    assert len(calls) == 1
    assert "/api/v1/contacts/contacts/" in calls[0]
    assert loaded.contact_id == remote_uuid
    assert loaded.name == "Vikram Joshi"
    assert loaded.stage == LeadStage.QUOTATION_SENT
    assert loaded.lead_score == 88
    assert loaded.priority == Priority.HIGH
    assert loaded.budget_inr == 175000
    assert loaded.interested_product == "Apex ErgoPro Mesh Office Chair"
    assert loaded.city == "Pune"
    assert loaded.business == "Joshi CoWork"
    assert loaded.tags == ["Hot Lead", "Bulk Order"]

    mirror = db_session.get(ContactMirror, "+919822001122")
    assert mirror is not None
    assert mirror.kipps_contact_id == remote_uuid

    # Second read uses local cache (0 extra HTTP calls) unless fetch_remote=True
    cached = client.get_contact_by_phone("+91 98220-01122")
    assert cached is not None and cached.contact_id == remote_uuid
    assert len(calls) == 1

    # Fail-open when remote GET returns 500
    def err_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="Server Error")

    failing_client = LiveKippsClient(
        db_session,
        settings=_live_settings(),
        http_client=httpx.Client(transport=httpx.MockTransport(err_handler)),
    )
    assert failing_client.get_contact_by_phone("9811122233") is None


# ---------------------------------------------------------------------------
# 3. Create (POST) vs. Update (PATCH) + Duplicate-Phone 400 Fallback
# ---------------------------------------------------------------------------


def test_contacts_rest_create_then_patch_and_assignee_on_handoff(db_session) -> None:
    created_uuid = "99999999-1111-2222-3333-444444444444"
    assignee_uuid = "77777777-8888-9999-0000-111111111111"
    requests_log: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"count": 0, "results": []})
        body = json.loads(request.content.decode("utf-8"))
        requests_log.append(
            {"method": request.method, "url": str(request.url), "json": body}
        )
        return httpx.Response(201 if request.method == "POST" else 200, json={"id": created_uuid})

    client = LiveKippsClient(
        db_session,
        settings=_live_settings(KIPPS_DEFAULT_ASSIGNEE_ID=assignee_uuid),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    # First sync -> POST /api/v1/contacts/contacts/
    first = client.upsert_contact(
        KippsContact(
            phone="9876512345",
            name="Aditi Sharma",
            city="Mumbai",
            business="Sharma Designs",
            budget_inr=150000,
            interested_product="Standing Desk",
            lead_score=82,
            priority=Priority.HIGH,
            stage=LeadStage.QUALIFIED,
            tags=["Hot Lead", "Hot Lead", "Lang:EN"],
            custom_fields={"language": "en"},
        ),
        sync_remote=True,
    )
    assert first.contact_id == created_uuid
    assert len(requests_log) == 1
    post_req = requests_log[0]
    assert post_req["method"] == "POST"
    assert post_req["url"] == "https://backend.kipps.ai/api/v1/contacts/contacts/"
    assert post_req["json"]["phone_number"] == "+919876512345"
    assert post_req["json"]["first_name"] == "Aditi"
    assert post_req["json"]["last_name"] == "Sharma"
    assert post_req["json"]["tags"] == ["Hot Lead", "Lang:EN"]
    assert post_req["json"]["source"] == "WHATSAPP"
    assert post_req["json"]["custom_fields"]["lead_stage"] == "QUALIFIED"
    assert post_req["json"]["custom_fields"]["business_name"] == "Sharma Designs"
    assert "assignee" not in post_req["json"]

    # Subsequent update -> PATCH /api/v1/contacts/contacts/{uuid}/
    second = client.update_stage_and_tags(
        "9876512345",
        LeadStage.QUOTATION_SENT,
        ["Bulk Order"],
        {"quote_id": "QT-777"},
    )
    assert second.contact_id == created_uuid
    assert len(requests_log) == 2
    patch_req = requests_log[1]
    assert patch_req["method"] == "PATCH"
    assert patch_req["url"] == f"https://backend.kipps.ai/api/v1/contacts/contacts/{created_uuid}/"
    assert patch_req["json"]["tags"] == ["Hot Lead", "Lang:EN", "Bulk Order"]
    assert patch_req["json"]["custom_fields"]["lead_stage"] == "QUOTATION_SENT"

    # Handoff without KIPPS_HANDOFF_WEBHOOK_URL -> PATCHes Contact with Needs Human Review & assignee
    handoff_res = client.handoff_to_human(
        "9876512345",
        ConversationSummary(
            intent=Intent.DISCOUNT_REQUEST,
            budget_inr=150000,
            products=["Standing Desk"],
            actions_taken=["human_handoff_triggered"],
            lead_score=82,
            next_best_action="Approve discount",
            current_stage=LeadStage.NEGOTIATION,
            sentiment="neutral",
            owner_brief="Customer asked for 15% discount.",
        ),
    )
    assert handoff_res["status"] == "sent"
    assert handoff_res["assignee"] == assignee_uuid
    assert len(requests_log) == 3
    ho_patch = requests_log[2]
    assert ho_patch["method"] == "PATCH"
    assert "Needs Human Review" in ho_patch["json"]["tags"]
    assert ho_patch["json"]["custom_fields"]["owner_brief"] == "Customer asked for 15% discount."
    assert ho_patch["json"]["assignee"] == assignee_uuid


def test_duplicate_phone_post_400_falls_back_to_search_and_patch(db_session) -> None:
    existing_uuid = "55555555-6666-7777-8888-999999999999"
    seq: list[tuple[str, str]] = []
    get_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_count
        seq.append((request.method, str(request.url)))
        if request.method == "GET":
            get_count += 1
            if get_count == 1:
                return httpx.Response(200, json={"count": 0, "results": []})
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "results": [{"id": existing_uuid, "phone_number": "+919800011223"}],
                },
            )
        if request.method == "POST":
            return httpx.Response(400, json={"phone_number": ["Contact already exists."]})
        if request.method == "PATCH":
            return httpx.Response(200, json={"id": existing_uuid})
        return httpx.Response(404)

    client = LiveKippsClient(
        db_session,
        settings=_live_settings(),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    saved = client.upsert_contact(
        KippsContact(phone="9800011223", name="Nikhil Rao", stage=LeadStage.QUALIFIED),
        sync_remote=True,
    )
    assert saved.contact_id == existing_uuid
    assert [m for m, _ in seq] == ["GET", "POST", "GET", "PATCH"]
    assert seq[-1][1] == f"https://backend.kipps.ai/api/v1/contacts/contacts/{existing_uuid}/"


# ---------------------------------------------------------------------------
# 4. Exact Kipps PhoneCall Voice Outcome Mapping
# ---------------------------------------------------------------------------


def test_voice_outcome_exact_kipps_phonecall_enums(api_client) -> None:
    client, _outbox, SessionLocal = api_client

    # A. call_end_status="completed" with end_user_number & call_transcript & room_name
    phone_done = "9844112233"
    client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "v1-vo-done",
            "phone": phone_done,
            "sender_name": "Kiran",
            "text": "Need 15 ergonomic chairs.",
        },
    )
    resp_done = client.post(
        "/api/v1/webhooks/kipps/voice-outcome",
        json={
            "end_user_number": f"+91{phone_done}",
            "call_end_status": "completed",
            "call_transcript": "Customer confirmed delivery for Friday.",
            "room_name": "room_kipps_001",
        },
    )
    assert resp_done.status_code == 200
    data_done = resp_done.json()
    assert data_done["stage"] == LeadStage.NEGOTIATION.value
    assert data_done["escalated"] is False
    assert data_done["cancelled_followups"] == 4
    assert "Voice Re-engaged" in data_done["contact"]["tags"]

    # B. Unanswered Kipps enums: "cut mid ring", "no answer", "answered but did not speak"
    for idx, enum_status in enumerate(
        ("cut mid ring", "no answer", "answered but did not speak"), start=1
    ):
        phone_fail = f"984422330{idx}"
        client.post(
            "/api/v1/ops/process",
            json={
                "message_id": f"v1-vo-fail-{idx}",
                "phone": phone_fail,
                "sender_name": f"Lead {idx}",
                "text": "Need 10 ergonomic chairs.",
            },
        )
        resp_fail = client.post(
            "/api/v1/webhooks/kipps/voice-outcome",
            json={
                "to_phone_number": phone_fail,
                "call_end_status": enum_status,
                "room_name": f"room_fail_{idx}",
            },
        )
        assert resp_fail.status_code == 200
        fail_data = resp_fail.json()
        assert fail_data["escalated"] is True
        assert fail_data["cancelled_followups"] == 4
        assert "Voice Unanswered" in fail_data["contact"]["tags"]

    # C. call_end_status="started" -> ignored safely without mutating stage or escalating
    phone_started = "9844334455"
    client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "v1-vo-started",
            "phone": phone_started,
            "sender_name": "Ritu",
            "text": "Need 10 ergonomic chairs.",
        },
    )
    resp_started = client.post(
        "/api/v1/webhooks/kipps/voice-outcome",
        json={
            "end_user_number": phone_started,
            "call_end_status": "started",
            "room_name": "room_started_1",
        },
    )
    assert resp_started.status_code == 200
    assert resp_started.json()["status"] == "ignored"
    assert resp_started.json()["reason"] == "call_in_progress"

    with SessionLocal() as db:
        conv = db.scalar(select(Conversation).where(Conversation.phone == f"+91{phone_started}"))
        assert conv is not None
        assert conv.escalated is False
        assert conv.stage == LeadStage.QUOTATION_SENT.value
        pending = list(
            db.scalars(
                select(FollowUp).where(
                    FollowUp.phone == f"+91{phone_started}",
                    FollowUp.status == FollowUpStatus.PENDING.value,
                )
            )
        )
        assert len(pending) == 4


# ---------------------------------------------------------------------------
# 5. Idempotent Bootstrap Script Logic (MockTransport)
# ---------------------------------------------------------------------------


def test_bootstrap_kipps_crm_idempotent_dry_run_and_apply() -> None:
    posted_fields: list[dict[str, Any]] = []
    posted_tags: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/tenant/organizations/":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "org-1",
                        "name": "Apex Org",
                        "available_credits": "990",
                        "can_use_own_api_key": True,
                    }
                ],
            )
        if request.method == "GET" and path == "/api/v1/contacts/custom-fields/":
            return httpx.Response(
                200,
                json=[{"id": "cf-1", "name": "lead_stage", "type": "single_select"}],
            )
        if request.method == "POST" and path == "/api/v1/contacts/custom-fields/":
            body = json.loads(request.content.decode("utf-8"))
            posted_fields.append(body)
            return httpx.Response(201, json={"id": "cf-new", **body})
        if request.method == "GET" and path == "/api/v1/contacts/tags/":
            return httpx.Response(
                200,
                json=[
                    {"id": "tag-1", "name": "Hot Lead"},
                    {"id": "tag-2", "name": "Lang:EN"},
                ],
            )
        if request.method == "POST" and path == "/api/v1/contacts/tags/":
            body = json.loads(request.content.decode("utf-8"))
            posted_tags.append(body)
            return httpx.Response(201, json={"id": "tag-new", **body})
        if request.method == "GET" and path == "/campaign/campaigns/":
            return httpx.Response(
                200,
                json=[
                    {
                        "uuid": "camp-uuid-1",
                        "name": "WA Followup",
                        "audience_source": "WORKFLOW_WEBHOOK",
                        "status": "ongoing",
                    }
                ],
            )
        if request.method == "GET" and path == "/integrations/whatsapp-user/":
            return httpx.Response(
                200,
                json=[{"uuid": "wa-uuid-1", "whatsapp_number": "+919999988888"}],
            )
        return httpx.Response(404)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))

    # Dry-run makes zero POSTs and plans only missing items
    dry_report = bootstrap_kipps_crm(
        base_url="https://backend.kipps.ai",
        api_key="test-key",
        apply=False,
        http_client=http_client,
    )
    assert dry_report["mode"] == "dry_run"
    assert posted_fields == []
    assert posted_tags == []
    assert dry_report["custom_fields"]["existing"] == ["lead_stage"]
    assert len(dry_report["custom_fields"]["planned"]) == len(REQUIRED_CUSTOM_FIELDS) - 1
    assert dry_report["tags"]["existing"] == ["Hot Lead", "Lang:EN"]
    assert len(dry_report["tags"]["planned"]) == len(REQUIRED_TAGS) - 2
    assert dry_report["campaigns"][0]["uuid"] == "camp-uuid-1"
    assert dry_report["whatsapp_users"][0]["whatsapp_number"] == "+919999988888"

    # Apply creates only the missing custom fields and tags
    apply_report = bootstrap_kipps_crm(
        base_url="https://backend.kipps.ai",
        api_key="test-key",
        apply=True,
        http_client=http_client,
    )
    assert apply_report["mode"] == "apply"
    assert len(posted_fields) == len(REQUIRED_CUSTOM_FIELDS) - 1
    assert all(f["name"] != "lead_stage" for f in posted_fields)
    assert len(posted_tags) == len(REQUIRED_TAGS) - 2
    assert all(t["name"] not in {"Hot Lead", "Lang:EN"} for t in posted_tags)
