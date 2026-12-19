"""Unit tests for live Kipps WhatsApp integration fixes:
- Signed public quotation PDF URLs and ?token= auth
- Placeholder phone detection, header/body extraction, and Kipps API caller fallback
- Digit-normalized contact matching preventing duplicate WhatsApp contacts
- Conversation transcript pre-wrap CSS
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
import sys
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from app.core.config import (
    Settings,
    build_quotation_pdf_url,
    get_settings,
    sign_quotation_token,
)
import app.db.session as db_session_module
from app.db.session import get_engine, init_db
from app.graph.workflow import build_opspilot_graph
from app.integrations.kipps_client import (
    LiveKippsClient,
    is_unresolved_phone,
)
import app.main as main_module
from app.models.schemas import Intent, KippsContact, LeadStage
from app.services.llm_client import LLMClient


@pytest.fixture()
def isolated_app(tmp_path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "live_fixes.db"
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
    monkeypatch.setattr(
        main_module, "init_db", lambda: init_db(target_engine=test_engine)
    )
    get_settings.cache_clear()
    try:
        with TestClient(main_module.app) as client:
            yield client, TestingSessionLocal
    finally:
        get_settings.cache_clear()
        test_engine.dispose()


@pytest.fixture()
def db_session(tmp_path):
    engine = get_engine(f"sqlite:///{tmp_path / 'kipps_dedup.db'}")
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


def test_signed_pdf_url_generation_and_whatsapp_normalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signed_settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        PUBLIC_BASE_URL="https://opspilot.onrender.com/",
        OPSPILOT_API_KEY="super-secret-key",
        LLM_MODE="mock",
    )
    assert signed_settings.public_base_url == "https://opspilot.onrender.com"
    expected_sig = sign_quotation_token("QT-AB12", "super-secret-key")
    expected_url = (
        f"https://opspilot.onrender.com/api/v1/quotations/QT-AB12/pdf?token={expected_sig}"
    )
    assert build_quotation_pdf_url("QT-AB12", signed_settings) == expected_url

    unsigned_settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        PUBLIC_BASE_URL="https://opspilot.onrender.com/",
        OPSPILOT_API_KEY="",
    )
    assert (
        build_quotation_pdf_url("QT-AB12", unsigned_settings)
        == "https://opspilot.onrender.com/api/v1/quotations/QT-AB12/pdf"
    )

    client = LLMClient(settings=signed_settings)
    monkeypatch.setattr(
        client,
        "complete_text",
        lambda system_prompt, user_prompt: (
            "Here is your quote: [Download PDF](/api/v1/quotations/QT-AB12/pdf)\n"
            "Backup: `https://opspilot.onrender.com/api/v1/quotations/QT-AB12/pdf`"
        ),
    )
    compiled = build_opspilot_graph(
        db=None, llm_client=client, settings=signed_settings
    )
    res = compiled.nodes["compose_reply"].invoke(
        {
            "event": {"text": "Send quote"},
            "qualification": {"language": "en", "intent": Intent.BULK_PURCHASE.value},
            "contact": {"name": "Chinmay"},
            "business_action_result": {"quote_id": "QT-AB12", "total_inr": 10000},
            "history": [],
            "trace": [],
        }
    )
    reply = res["reply_text"]
    assert "`" not in reply
    assert "[Download PDF]" not in reply
    assert expected_url in reply

    # Also appended automatically if LLM omits the URL when a quote was generated
    monkeypatch.setattr(
        client,
        "complete_text",
        lambda system_prompt, user_prompt: "Quote QT-CD34 is ready.",
    )
    res2 = compiled.nodes["compose_reply"].invoke(
        {
            "event": {"text": "Send quote"},
            "qualification": {"language": "en", "intent": Intent.BULK_PURCHASE.value},
            "contact": {"name": "Chinmay"},
            "business_action_result": {"quote_id": "QT-CD34", "total_inr": 12000},
            "history": [],
            "trace": [],
        }
    )
    expected_url_2 = build_quotation_pdf_url("QT-CD34", signed_settings)
    assert expected_url_2 in res2["reply_text"]


def test_quotation_pdf_token_auth_and_other_routes_protected(
    isolated_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _SessionLocal = isolated_app
    api_key = "test-opspilot-secret"
    monkeypatch.setenv("OPSPILOT_API_KEY", api_key)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://opspilot.onrender.com/")
    get_settings.cache_clear()

    ops_resp = client.post(
        "/api/v1/ops/process",
        headers={"X-OpsPilot-Key": api_key},
        json={
            "message_id": "pdf-auth-1",
            "phone": "+919152792707",
            "sender_name": "Chinmay",
            "text": "Need 10 ergonomic chairs for Pune office.",
        },
    )
    assert ops_resp.status_code == 200
    quote_id = ops_resp.json()["business_action_result"]["quote_id"]
    pdf_url = ops_resp.json()["business_action_result"]["pdf_url"]
    token = sign_quotation_token(quote_id, api_key)
    assert pdf_url == f"https://opspilot.onrender.com/api/v1/quotations/{quote_id}/pdf?token={token}"

    # Valid ?token= works without X-OpsPilot-Key
    ok_token = client.get(f"/api/v1/quotations/{quote_id}/pdf?token={token}")
    assert ok_token.status_code == 200
    assert ok_token.headers["content-type"].startswith("application/pdf")
    assert ok_token.content.startswith(b"%PDF-")

    # Missing token & header -> 401
    missing = client.get(f"/api/v1/quotations/{quote_id}/pdf")
    assert missing.status_code == 401

    # Invalid token & no header -> 401
    invalid = client.get(f"/api/v1/quotations/{quote_id}/pdf?token=deadbeefdeadbeef")
    assert invalid.status_code == 401

    # Valid X-OpsPilot-Key header still works for dashboard downloads
    ok_header = client.get(
        f"/api/v1/quotations/{quote_id}/pdf",
        headers={"X-OpsPilot-Key": api_key},
    )
    assert ok_header.status_code == 200

    # Other /api/v1/* routes still strictly require X-OpsPilot-Key even with ?token=
    other = client.get(f"/api/v1/dashboard/overview?token={token}")
    assert other.status_code == 401


def test_placeholder_phone_detection_and_header_body_fallback(
    isolated_app, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client, _SessionLocal = isolated_app

    for raw in ("", "   ", "unknown", "+919876543210", "9876543210", "919876543210"):
        assert is_unresolved_phone(raw) is True
    assert is_unresolved_phone("+919152792707") is False
    assert is_unresolved_phone("919152792707") is False

    monkeypatch.setenv("OPSPILOT_API_KEY", "secret-hdr-123")
    get_settings.cache_clear()

    with caplog.at_level(logging.INFO):
        resp_hdr = client.post(
            "/api/v1/ops/process",
            headers={
                "X-OpsPilot-Key": "secret-hdr-123",
                "X-User-Phone": "+919152792707",
            },
            json={
                "message_id": "hdr-fb-1",
                "phone": "9876543210",
                "sender_name": "Chinmay",
                "text": "Hi, show me chairs",
            },
        )
    assert resp_hdr.status_code == 200
    assert resp_hdr.json()["contact"]["phone"] == "+919152792707"
    assert "secret-hdr-123" not in caplog.text
    assert "[REDACTED]" in caplog.text

    resp_body = client.post(
        "/api/v1/ops/process",
        headers={"X-OpsPilot-Key": "secret-hdr-123"},
        json={
            "message_id": "body-fb-1",
            "phone": "unknown",
            "phone_number": "919152792707",
            "text": "Price for standing desks",
        },
    )
    assert resp_body.status_code == 200
    assert resp_body.json()["contact"]["phone"] == "+919152792707"

    resp_missing = client.post(
        "/api/v1/ops/process",
        headers={"X-OpsPilot-Key": "secret-hdr-123"},
        json={"message_id": "miss-1", "phone": "", "text": "Hello"},
    )
    assert resp_missing.status_code == 422


def test_kipps_live_caller_fallback_via_whatsapp_conversations_and_contacts(
    isolated_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, SessionLocal = isolated_app
    monkeypatch.setenv("KIPPS_MODE", "live")
    monkeypatch.setenv("KIPPS_API_KEY", "kipps-test-key")
    get_settings.cache_clear()

    # 1. Primary endpoint: /integrations/whatsapp-conversation-by-number/
    def conv_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/integrations/whatsapp-conversation-by-number/" in url:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "phone_number": "919876543210",
                            "profile_name": "Dummy",
                            "last_user_message": "Need 5 ergonomic chairs today",
                            "updated_at": "2026-12-19T12:00:00Z",
                        },
                        {
                            "phone_number": "919152792707",
                            "profile_name": "Chinmay",
                            "last_user_message": "Need 5 ergonomic chairs today",
                            "updated_at": "2026-12-19T11:55:00Z",
                        },
                    ]
                },
            )
        if request.method == "GET" and "/api/v1/contacts/contacts/" in url:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "aaaaaaaa-bbbb-cccc-dddd-000000000001",
                            "phone_number": "919152792707",
                            "first_name": "Chinmay",
                            "source": "WHATSAPP",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"id": "aaaaaaaa-bbbb-cccc-dddd-000000000001"},
        )

    def make_live_client(db, settings=None):
        return LiveKippsClient(
            db,
            settings=settings or get_settings(),
            http_client=httpx.Client(transport=httpx.MockTransport(conv_handler)),
        )

    monkeypatch.setattr("app.api.routes.get_kipps_client", make_live_client)

    resp = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "live-fb-1",
            "phone": "+919876543210",
            "sender_name": "Customer",
            "text": "Need 5 ergonomic chairs today",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["contact"]["phone"] == "+919152792707"
    assert data["contact"]["name"] == "Chinmay"

    # 2. Secondary fallback to /api/v1/contacts/contacts/ when conversations endpoint fails
    def contacts_fallback_handler(request: httpx.Request) -> httpx.Response:
        if "/integrations/whatsapp-conversation-by-number/" in str(request.url):
            return httpx.Response(500, text="error")
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": "11111111-1111-1111-1111-111111111111",
                        "phone_number": "+919876543210",
                        "first_name": "Placeholder",
                        "source": "WHATSAPP",
                        "updated_at": "2026-12-19T12:00:00Z",
                    },
                    {
                        "id": "22222222-2222-2222-2222-222222222222",
                        "phone_number": "919152792707",
                        "first_name": "Chinmay",
                        "source": "WHATSAPP",
                        "updated_at": "2026-12-19T11:50:00Z",
                    },
                ]
            },
        )

    with SessionLocal() as db:
        live = LiveKippsClient(
            db,
            settings=get_settings(),
            http_client=httpx.Client(
                transport=httpx.MockTransport(contacts_fallback_handler)
            ),
        )
        assert live.resolve_recent_whatsapp_caller(text="hello") == (
            "+919152792707",
            "Chinmay",
        )


def test_digit_normalized_contact_matching_prevents_duplicates(db_session) -> None:
    existing_uuid = "33333333-4444-5555-6666-777777777777"
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        entry: dict[str, Any] = {
            "method": request.method,
            "url": str(request.url),
        }
        if request.method in ("POST", "PATCH"):
            entry["json"] = json.loads(request.content.decode("utf-8"))
        seen.append(entry)

        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "results": [
                        {
                            "id": existing_uuid,
                            "phone_number": "919152792707",
                            "first_name": "Chinmay",
                            "last_name": None,
                            "source": "WHATSAPP",
                            "tags": [],
                            "custom_fields": {},
                        }
                    ],
                },
            )
        if request.method == "PATCH":
            return httpx.Response(200, json={"id": existing_uuid})
        return httpx.Response(201, json={"id": "duplicate-should-not-happen"})

    settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        KIPPS_MODE="live",
        KIPPS_API_BASE_URL="https://backend.kipps.ai",
        KIPPS_API_KEY="kipps-test-key",
    )
    client = LiveKippsClient(
        db_session,
        settings=settings,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    saved = client.upsert_contact(
        KippsContact(
            phone="+919152792707",
            name="Unknown",
            stage=LeadStage.QUALIFIED,
        ),
        sync_remote=True,
    )
    assert saved.contact_id == existing_uuid
    assert [r["method"] for r in seen] == ["GET", "PATCH"]
    assert "search=9152792707" in seen[0]["url"]
    assert seen[1]["url"].endswith(f"/api/v1/contacts/contacts/{existing_uuid}/")
    assert seen[1]["json"]["phone_number"] == "919152792707"
    assert seen[1]["json"]["first_name"] == "Chinmay"


def test_styles_css_chat_bubble_pre_wrap() -> None:
    css = Path("app/static/styles.css").read_text(encoding="utf-8")
    idx = css.index(".chat-bubble {")
    block = css[idx : css.index("}", idx) + 1]
    assert "white-space: pre-wrap;" in block
