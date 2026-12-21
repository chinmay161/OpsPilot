"""Unit tests for Owner Counter-Offer workflow, mr_latn prompt polish, and credit metric fix."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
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

from app.core.config import Settings, build_quotation_pdf_url, get_settings
from app.db.models import ContactMirror, Conversation, KippsUsageLog, Quotation
import app.db.session as db_session_module
from app.db.session import get_engine, init_db
from app.graph.workflow import build_opspilot_graph
from app.integrations.kipps_client import (
    LiveKippsClient,
    render_escalation_template_text,
)
import app.main as main_module
from app.models.schemas import Intent, KippsContact, LeadStage
from app.services.dashboard_service import get_dashboard_overview
from app.services.llm_client import LLMClient


@pytest.fixture()
def api_app(tmp_path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "counter_offer.db"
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


def _seed_escalated_desk_quote(db, phone: str = "+919152792707") -> str:
    quote_id = "QT-OLD18"
    db.add(
        ContactMirror(
            phone=phone,
            kipps_contact_id="mock_co_1",
            data_json=KippsContact(
                phone=phone,
                name="Chinmay",
                stage=LeadStage.NEGOTIATION,
                tags=["Needs Human Review", "Discount Requested"],
            ).model_dump_json(),
        )
    )
    db.add(
        Conversation(
            id="conv_co_1",
            phone=phone,
            stage=LeadStage.NEGOTIATION.value,
            language="en",
            escalated=True,
            messages_json=json.dumps(
                [
                    {
                        "role": "user",
                        "text": "Give me 18% discount on 15 standing desks",
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                ]
            ),
            trace_json="[]",
            summary_json=json.dumps(
                {
                    "current_stage": "NEGOTIATION",
                    "owner_brief": "Customer requested 18% discount",
                }
            ),
        )
    )
    # 15 * 28,000 = 4,20,000 subtotal
    db.add(
        Quotation(
            quote_id=quote_id,
            phone=phone,
            items_json=json.dumps(
                [
                    {
                        "sku": "AFS-DSK-002",
                        "name": "Apex Sit-Stand Motorized Desk (150 cm x 75 cm)",
                        "quantity": 15,
                        "unit_price_inr": "28000.00",
                    }
                ]
            ),
            subtotal_inr=Decimal("420000.00"),
            discount_pct=Decimal("18.00"),
            gst_inr=Decimal("61992.00"),
            total_inr=Decimal("406392.00"),
            status="PENDING_APPROVAL",
        )
    )
    db.commit()
    return quote_id


def test_counter_offer_recalculates_gst_dispatches_campaign_and_validates_range(
    api_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, SessionLocal = api_app
    phone = "+919152792707"

    with SessionLocal() as db:
        old_qid = _seed_escalated_desk_quote(db, phone=phone)

    # Invalid counter percentages rejected with 400
    for bad_pct in (-5, 60):
        bad_resp = client.post(
            f"/api/v1/conversations/{phone}/resolve",
            json={
                "target_stage": "NEGOTIATION",
                "counter_discount_pct": bad_pct,
                "resolution_note": "Bad pct",
            },
        )
        assert bad_resp.status_code == 400

    # Mock live Kipps REST + Campaign 1 webhook
    webhook_posts: list[dict[str, Any]] = []
    rest_patches: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"results": []})
        body = json.loads(request.content.decode("utf-8"))
        if "campaign/webhook/handoff" in str(request.url):
            webhook_posts.append(body)
        elif "/api/v1/contacts/contacts/" in str(request.url):
            rest_patches.append(body)
        return httpx.Response(200, json={"id": "55555555-6666-7777-8888-999999999999"})

    monkeypatch.setenv("PUBLIC_BASE_URL", "https://opspilot.onrender.com")
    monkeypatch.setenv("OPSPILOT_API_KEY", "co-secret")
    monkeypatch.setenv("KIPPS_MODE", "live")
    monkeypatch.setenv("KIPPS_API_KEY", "kipps-co-key")
    monkeypatch.setenv(
        "KIPPS_HANDOFF_CAMPAIGN_WEBHOOK_URL",
        "https://backend.kipps.ai/campaign/webhook/handoff/",
    )
    get_settings.cache_clear()
    live_settings = get_settings()

    monkeypatch.setattr(
        "app.api.routes.get_kipps_client",
        lambda db, settings=None: LiveKippsClient(
            db,
            settings=live_settings,
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        ),
    )

    resp = client.post(
        f"/api/v1/conversations/{phone}/resolve",
        headers={"X-OpsPilot-Key": "co-secret"},
        json={
            "target_stage": "NEGOTIATION",
            "counter_discount_pct": 12,
            "resolution_note": "Best possible bulk rate",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["stage"] == LeadStage.NEGOTIATION.value
    assert data["escalated"] is False
    assert data["counter_discount_pct"] == pytest.approx(12.0)
    assert data["approved_quote_id"] != old_qid
    assert data["approved_quote_status"] == "ISSUED"
    assert data["customer_notified"] is True

    new_qid = data["approved_quote_id"]
    expected_pdf = build_quotation_pdf_url(new_qid, live_settings)
    assert data["pdf_url"] == expected_pdf

    # Exact math check:
    # subtotal = 15 * 28000 = 420,000.00
    # 12% discount = 50,400.00 -> taxable = 369,600.00
    # 18% GST = 66,528.00 -> grand total = 436,128.00
    with SessionLocal() as db:
        old_q = db.get(Quotation, old_qid)
        new_q = db.get(Quotation, new_qid)
        assert old_q is not None and old_q.status == "SUPERSEDED"
        assert new_q is not None and new_q.status == "ISSUED"
        assert new_q.subtotal_inr == Decimal("420000.00")
        assert new_q.discount_pct == Decimal("12.00")
        assert new_q.gst_inr == Decimal("66528.00")
        assert new_q.total_inr == Decimal("436128.00")

        conv = db.get(Conversation, "conv_co_1")
        assert conv is not None and conv.escalated is False
        msgs = json.loads(conv.messages_json)
        assert any(
            m.get("role") == "system"
            and "[Owner Counter-Offer -> NEGOTIATION]" in str(m.get("text"))
            and "12%" in str(m.get("text"))
            and "4,36,128" in str(m.get("text"))
            for m in msgs
        )
        owner_updates = [
            m
            for m in msgs
            if m.get("role") == "assistant" and m.get("author") == "owner_resolution"
        ]
        assert len(owner_updates) == 1
        expected_status = (
            f"Counter-offer: 12% discount approved (Total INR 4,36,128). "
            f"PDF: {expected_pdf} — reply YES to accept"
        )
        assert owner_updates[0]["text"] == render_escalation_template_text(
            "Chinmay", new_qid, expected_status
        )

    assert len(webhook_posts) == 1
    status_sum = webhook_posts[0]["status_summary"]
    assert "\n" not in status_sum
    assert not status_sum.endswith(".")
    assert status_sum.startswith("Counter-offer: 12% discount approved (Total INR 4,36,128).")
    assert expected_pdf in status_sum
    assert "reply YES to accept" in status_sum

    assert rest_patches
    last_patch = rest_patches[-1]
    assert "Needs Human Review" not in last_patch["tags"]
    assert "Owner Reviewed" in last_patch["tags"]
    assert last_patch["custom_fields"]["lead_stage"] == "NEGOTIATION"
    assert last_patch["custom_fields"]["last_quote_id"] == new_qid
    assert last_patch["custom_fields"]["next_best_action"]


def test_owner_whatsapp_counter_command_executes_counter_offer(
    api_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, SessionLocal = api_app
    owner_phone = "+919900112233"
    customer_phone = "+919152792707"
    monkeypatch.setenv("OWNER_PHONE", owner_phone)
    get_settings.cache_clear()

    with SessionLocal() as db:
        _seed_escalated_desk_quote(db, phone=customer_phone)

    resp = client.post(
        "/api/v1/ops/process",
        json={
            "message_id": "owner-counter-1",
            "phone": owner_phone,
            "text": "COUNTER 12",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["owner_command"] is True
    assert body["command"] == "COUNTER"
    assert body["target_phone"] == customer_phone
    assert body["stage"] == LeadStage.NEGOTIATION.value
    assert body["resolution"]["counter_discount_pct"] == pytest.approx(12.0)
    assert body["resolution"]["approved_quote_status"] == "ISSUED"


def test_dashboard_ui_has_counter_offer_controls() -> None:
    js = Path("app/static/app.js").read_text(encoding="utf-8")
    assert "counter-discount-input" in js
    assert "btn-resolve-counter" in js
    assert "Send Counter-Offer" in js
    assert "counter_discount_pct" in js


def test_mr_latn_compose_reply_prompt_has_natural_examples(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(DATABASE_URL="sqlite:///:memory:", LLM_MODE="mock")
    llm = LLMClient(settings=settings)
    seen: dict[str, str] = {}

    def fake_complete(sys_p: str, usr_p: str) -> str:
        seen["sys"] = sys_p
        return "Haa, stock madhe available aahe."

    monkeypatch.setattr(llm, "complete_text", fake_complete)
    compiled = build_opspilot_graph(db=None, llm_client=llm, settings=settings)
    compiled.nodes["compose_reply"].invoke(
        {
            "event": {"text": "Standing desk stock madhe aahe ka?"},
            "qualification": {"language": "mr_latn", "intent": Intent.INVENTORY_ENQUIRY.value},
            "contact": {"name": "Sneha"},
            "business_action_result": {},
            "history": [],
            "trace": [],
        }
    )
    assert "Haa, stock madhe available aahe" in seen["sys"]
    assert "Bulk discount:" in seen["sys"]
    assert "Tumhala quote hava aahe ka? Krupaya sanga." in seen["sys"]
    assert "Hindi-Marathi hybrid" in seen["sys"]


def test_cost_per_convo_ignores_api_log_row_count_for_billing_credits(
    api_app,
) -> None:
    _client, SessionLocal = api_app
    with SessionLocal() as db:
        now = datetime.now(timezone.utc)
        msgs = []
        for i in range(14):
            msgs.append({"role": "user", "text": f"msg {i}", "timestamp": now.isoformat()})
            msgs.append({"role": "assistant", "text": f"rep {i}", "timestamp": now.isoformat()})
        db.add(
            Conversation(
                id="conv_cost_1",
                phone="+919877990011",
                stage=LeadStage.QUOTATION_SENT.value,
                language="en",
                messages_json=json.dumps(msgs),
                trace_json="[]",
                summary_json="{}",
            )
        )
        # Simulate 30 REST/webhook KippsUsageLog rows (must NOT show 30.00 cr!)
        for _ in range(30):
            db.add(
                KippsUsageLog(
                    mode="live", action="contact_sync_rest", phone="+919877990011"
                )
            )
        db.commit()

        settings = Settings(DATABASE_URL="sqlite:///:memory:", KIPPS_MODE="live")
        ov = get_dashboard_overview(db=db, settings=settings)
        cost = ov["metrics"]["cost_per_conversation"]
        assert cost["total_ai_turns"] == 14
        assert cost["avg_turns_per_conversation"] == pytest.approx(14.0)
        assert cost["credits_basis"] == "estimated_0.35_per_turn"
        assert cost["estimated_kipps_credits_per_convo"] == pytest.approx(4.9)
        assert cost["live_api_calls"] == 30
        assert cost["live_api_calls_per_convo"] == pytest.approx(30.0)
