"""Unit tests for Item 5 (Google Sheet CSV catalogue + caching/sync) and Item 6 (Real DB metrics)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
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
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings, get_settings
from app.db.models import ContactMirror, Conversation, FollowUp, KippsUsageLog, Quotation
import app.db.session as db_session_module
from app.db.session import get_engine, init_db
import app.main as main_module
from app.models.schemas import FollowUpStatus, KippsContact, LeadStage
from app.services.business_actions import BusinessActionsService
from app.services.catalog_service import (
    get_catalog_status,
    load_catalogue,
    parse_catalog_csv,
    reset_catalog_cache,
)
from app.services.dashboard_service import get_dashboard_overview


@pytest.fixture(autouse=True)
def _clean_catalog_cache():
    reset_catalog_cache()
    yield
    reset_catalog_cache()


@pytest.fixture()
def db_session(tmp_path):
    engine = get_engine(f"sqlite:///{tmp_path / 'catalog_metrics.db'}")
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


@pytest.fixture()
def api_app(tmp_path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "catalog_api.db"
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


_SAMPLE_SHEET_CSV = """sku,name,category,unit_price_inr,stock_qty,bulk_min_qty,bulk_discount_pct,dispatch_days,aliases
AFS-CHR-001,Apex ErgoPro Mesh Office Chair,Office Seating,14000,30,10,8,3,"ergonomic chair,office chair"
AFS-DSK-002,Apex Sit-Stand Motorized Desk,Workstations & Desks,31000,18,5,10,5,"standing desk,sit-stand"
"""

_UPDATED_SHEET_CSV = """sku,name,category,unit_price_inr,stock_qty,bulk_min_qty,bulk_discount_pct,dispatch_days,aliases
AFS-CHR-001,Apex ErgoPro Mesh Office Chair,Office Seating,15000,12,10,8,2,"ergonomic chair,office chair"
AFS-DSK-002,Apex Sit-Stand Motorized Desk,Workstations & Desks,32500,5,5,10,4,"standing desk,sit-stand"
"""


# ---------------------------------------------------------------------------
# 1. Valid CSV Export + Price/Stock Edit Reflected Immediately in Quote
# ---------------------------------------------------------------------------


def test_parse_exported_catalog_csv_and_sheet_price_drives_quote(
    db_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    exported_path = Path("docs/apex_catalog_sheet.csv")
    assert exported_path.exists()
    exported_items = parse_catalog_csv(exported_path.read_text(encoding="utf-8"))
    assert len(exported_items) == 6
    assert any(it.sku == "AFS-DSK-002" for it in exported_items)
    assert all(it.aliases for it in exported_items)

    # Load edited Google Sheet CSV -> BusinessActionsService immediately quotes new price/stock
    sheet_url = "https://docs.google.com/spreadsheets/d/demo/pub?output=csv"
    monkeypatch.setenv("CATALOG_SHEET_CSV_URL", sheet_url)
    monkeypatch.setenv("CATALOG_CACHE_TTL_SECONDS", "60")
    get_settings.cache_clear()

    def fake_get(url: str, timeout: float = 5.0, follow_redirects: bool = True):
        assert follow_redirects is True
        assert timeout == 5.0
        return httpx.Response(
            200,
            text=_SAMPLE_SHEET_CSV,
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(httpx, "get", fake_get)

    svc = BusinessActionsService(db_session)
    quote = svc.generate_quotation("+919800112233", "AFS-DSK-002", quantity=2)
    assert quote["unit_price_inr"] == Decimal("31000.00")
    assert quote["available_stock"] == 18

    status = get_catalog_status()
    assert status["source"] == "google_sheet"
    assert status["sku_count"] == 2
    assert status["last_error"] == ""
    assert status["last_synced_at"] is not None


# ---------------------------------------------------------------------------
# 2. Cache TTL Reuse & POST /api/v1/catalog/sync Forced Refresh
# ---------------------------------------------------------------------------


def test_catalog_cache_ttl_reuse_and_forced_sync_endpoint(
    api_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _SessionLocal = api_app
    sheet_url = "https://docs.google.com/spreadsheets/d/demo/pub?output=csv"
    monkeypatch.setenv("CATALOG_SHEET_CSV_URL", sheet_url)
    monkeypatch.setenv("CATALOG_CACHE_TTL_SECONDS", "300")
    monkeypatch.setenv("OPSPILOT_API_KEY", "cat-secret")
    get_settings.cache_clear()

    calls = {"count": 0, "body": _SAMPLE_SHEET_CSV}

    def fake_get(url: str, timeout: float = 5.0, follow_redirects: bool = True):
        calls["count"] += 1
        return httpx.Response(
            200,
            text=calls["body"],
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(httpx, "get", fake_get)

    # First load fetches remote CSV
    items1, st1 = load_catalogue(settings=get_settings(), clock=lambda: 100.0)
    assert calls["count"] == 1
    assert st1["source"] == "google_sheet"
    assert items1[0].unit_price_inr == Decimal("14000")

    # Within TTL -> cache reused (no second HTTP call)
    items2, _st2 = load_catalogue(settings=get_settings(), clock=lambda: 200.0)
    assert calls["count"] == 1
    assert items2[0].unit_price_inr == Decimal("14000")

    # Edit sheet, POST /api/v1/catalog/sync bypasses TTL & refreshes immediately
    calls["body"] = _UPDATED_SHEET_CSV
    assert client.post("/api/v1/catalog/sync").status_code == 401
    sync_resp = client.post(
        "/api/v1/catalog/sync",
        headers={"X-OpsPilot-Key": "cat-secret"},
    )
    assert sync_resp.status_code == 200
    assert calls["count"] == 2
    sync_data = sync_resp.json()
    assert sync_data["source"] == "google_sheet"
    assert sync_data["sku_count"] == 2
    assert sync_data["last_error"] == ""

    # Overview exposes catalog_status
    ov = client.get(
        "/api/v1/dashboard/overview",
        headers={"X-OpsPilot-Key": "cat-secret"},
    )
    assert ov.status_code == 200
    assert ov.json()["catalog_status"]["source"] == "google_sheet"
    assert ov.json()["catalog_status"]["sku_count"] == 2


# ---------------------------------------------------------------------------
# 3. Resilience: HTTP Failure / Malformed CSV Fallbacks
# ---------------------------------------------------------------------------


def test_catalog_resilience_on_http_failure_and_malformed_csv() -> None:
    sheet_url = "https://docs.google.com/spreadsheets/d/broken/pub?output=csv"
    settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        CATALOG_SHEET_CSV_URL=sheet_url,
        CATALOG_CACHE_TTL_SECONDS=60,
    )

    # A. Cold cache + HTTP 500 -> falls back cleanly to local business_config.json
    def err_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="Server error")

    items_local, st_local = load_catalogue(
        settings=settings,
        http_client=httpx.Client(transport=httpx.MockTransport(err_handler)),
    )
    assert len(items_local) == 6
    assert st_local["source"] == "local_fallback"
    assert st_local["last_error"]

    # B. Cold cache + malformed CSV -> falls back cleanly to local business_config.json
    def bad_csv_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="sku,wrong_col\nAFS-1,abc\n")

    items_bad, st_bad = load_catalogue(
        settings=settings,
        force_refresh=True,
        http_client=httpx.Client(transport=httpx.MockTransport(bad_csv_handler)),
    )
    assert len(items_bad) == 6
    assert st_bad["source"] == "local_fallback"
    assert "missing required columns" in st_bad["last_error"].lower()

    # C. Warm sheet cache + subsequent timeout -> serves last-known-good sheet cache!
    def good_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_SAMPLE_SHEET_CSV)

    items_warm, st_warm = load_catalogue(
        settings=settings,
        force_refresh=True,
        http_client=httpx.Client(transport=httpx.MockTransport(good_handler)),
    )
    assert st_warm["source"] == "google_sheet"
    assert len(items_warm) == 2

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Sheet timed out")

    items_lkg, st_lkg = load_catalogue(
        settings=settings,
        force_refresh=True,
        http_client=httpx.Client(transport=httpx.MockTransport(timeout_handler)),
    )
    assert st_lkg["source"] == "google_sheet"
    assert len(items_lkg) == 2
    assert items_lkg[0].unit_price_inr == Decimal("14000")
    assert "timed out" in st_lkg["last_error"].lower()


# ---------------------------------------------------------------------------
# 4. Real Operations Metrics (Empty, Odd/Even Median, Recovery, Cost/Convo)
# ---------------------------------------------------------------------------


def _add_convo_and_quote(
    db,
    *,
    phone: str,
    stage: LeadStage,
    first_in_dt: datetime,
    quote_dt: Optional[datetime],
    quote_id: Optional[str],
    quote_status: str = "ISSUED",
    quote_total: Decimal = Decimal("100000.00"),
    ai_turns: int = 1,
    cancel_reason: Optional[str] = None,
    extra_user_msg_dt: Optional[datetime] = None,
) -> None:
    cf: dict[str, Any] = {}
    if cancel_reason:
        cf["last_followup_cancel_reason"] = cancel_reason
    db.add(
        ContactMirror(
            phone=phone,
            kipps_contact_id=f"c_{phone[-4:]}",
            data_json=KippsContact(
                phone=phone,
                name=f"Lead {phone[-4:]}",
                stage=stage,
                custom_fields=cf,
            ).model_dump_json(),
        )
    )
    msgs: list[dict[str, Any]] = [
        {"role": "user", "text": "Hi", "timestamp": first_in_dt.isoformat()}
    ]
    for i in range(ai_turns):
        msgs.append(
            {
                "role": "assistant",
                "text": f"Reply {i+1}",
                "timestamp": (first_in_dt + timedelta(seconds=2 + i)).isoformat(),
            }
        )
    if extra_user_msg_dt is not None:
        msgs.append(
            {
                "role": "user",
                "text": "Following up!",
                "timestamp": extra_user_msg_dt.isoformat(),
            }
        )
    db.add(
        Conversation(
            id=f"conv_{phone[-4:]}",
            phone=phone,
            stage=stage.value,
            language="en",
            messages_json=json.dumps(msgs),
            trace_json="[]",
            summary_json="{}",
            escalated=False,
        )
    )
    if quote_dt is not None and quote_id is not None:
        db.add(
            Quotation(
                quote_id=quote_id,
                phone=phone,
                items_json="[]",
                subtotal_inr=quote_total,
                discount_pct=Decimal("0.00"),
                gst_inr=Decimal("0.00"),
                total_inr=quote_total,
                status=quote_status,
                created_at=quote_dt,
            )
        )


def test_real_operations_metrics_empty_odd_even_recovery_and_cost(db_session) -> None:
    settings = Settings(DATABASE_URL="sqlite:///:memory:", KIPPS_MODE="mock", LLM_MODE="mock")

    # 1. Empty DB
    empty_ov = get_dashboard_overview(db=db_session, settings=settings)
    em = empty_ov["metrics"]
    assert em["median_time_to_quote_seconds"] is None
    assert em["quotes_sent"] == {
        "total": 0,
        "issued": 0,
        "pending_approval": 0,
        "paid": 0,
        "total_quoted_inr": 0.0,
    }
    assert em["followup_recovery"] == {
        "followed_up_contacts": 0,
        "recovered_contacts": 0,
        "recovery_rate_pct": None,
    }
    assert em["cost_per_conversation"]["avg_turns_per_conversation"] == 0.0
    assert em["cost_per_conversation"]["estimated_kipps_credits_per_convo"] == 0.0

    base = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)

    # 2. Odd count of quotes (3): deltas = [10s, 30s, 90s] -> median = 30.0s
    _add_convo_and_quote(
        db_session,
        phone="+919800000001",
        stage=LeadStage.QUOTATION_SENT,
        first_in_dt=base,
        quote_dt=base + timedelta(seconds=10),
        quote_id="QT-M1",
        quote_status="ISSUED",
        quote_total=Decimal("100000.00"),
        ai_turns=2,
    )
    _add_convo_and_quote(
        db_session,
        phone="+919800000002",
        stage=LeadStage.NEGOTIATION,
        first_in_dt=base,
        quote_dt=base + timedelta(seconds=30),
        quote_id="QT-M2",
        quote_status="PENDING_APPROVAL",
        quote_total=Decimal("200000.00"),
        ai_turns=1,
        extra_user_msg_dt=base + timedelta(hours=2),
    )
    _add_convo_and_quote(
        db_session,
        phone="+919800000003",
        stage=LeadStage.WON,
        first_in_dt=base,
        quote_dt=base + timedelta(seconds=90),
        quote_id="QT-M3",
        quote_status="PAID",
        quote_total=Decimal("300000.00"),
        ai_turns=3,
        cancel_reason="customer_replied",
    )
    # Follow-ups:
    # - 001: SENT, no reply, stage QUOTATION_SENT -> NOT recovered
    # - 002: SENT at +1h, replied at +2h -> RECOVERED
    # - 003: CANCELLED with customer_replied -> RECOVERED
    db_session.add(
        FollowUp(
            id="fu_m1",
            phone="+919800000001",
            step_number=1,
            channel="WHATSAPP",
            scheduled_for=base + timedelta(hours=1),
            executed_at=base + timedelta(hours=1),
            message_template="nudge 1",
            status=FollowUpStatus.SENT.value,
        )
    )
    db_session.add(
        FollowUp(
            id="fu_m2",
            phone="+919800000002",
            step_number=1,
            channel="WHATSAPP",
            scheduled_for=base + timedelta(hours=1),
            executed_at=base + timedelta(hours=1),
            message_template="nudge 2",
            status=FollowUpStatus.SENT.value,
        )
    )
    db_session.add(
        FollowUp(
            id="fu_m3",
            phone="+919800000003",
            step_number=1,
            channel="WHATSAPP",
            scheduled_for=base + timedelta(hours=1),
            executed_at=base + timedelta(minutes=30),
            message_template="nudge 3",
            status=FollowUpStatus.CANCELLED.value,
        )
    )
    db_session.commit()

    ov_odd = get_dashboard_overview(db=db_session, settings=settings)
    m_odd = ov_odd["metrics"]
    assert m_odd["median_time_to_quote_seconds"] == pytest.approx(30.0)
    assert m_odd["quotes_sent"] == {
        "total": 3,
        "issued": 1,
        "pending_approval": 1,
        "paid": 1,
        "total_quoted_inr": 600000.0,
    }
    assert m_odd["followup_recovery"] == {
        "followed_up_contacts": 3,
        "recovered_contacts": 2,
        "recovery_rate_pct": pytest.approx(66.7),
    }
    # 6 AI turns / 3 conversations = 2.0 avg turns -> 0.70 est credits/convo
    assert m_odd["cost_per_conversation"]["total_ai_turns"] == 6
    assert m_odd["cost_per_conversation"]["avg_turns_per_conversation"] == pytest.approx(2.0)
    assert m_odd["cost_per_conversation"]["credits_basis"] == "estimated_0.35_per_turn"
    assert m_odd["cost_per_conversation"]["estimated_kipps_credits_per_convo"] == pytest.approx(0.70)

    # 3. Even count of quotes (4): deltas = [10, 30, 90, 150] -> median = (30 + 90) / 2 = 60.0s
    _add_convo_and_quote(
        db_session,
        phone="+919800000004",
        stage=LeadStage.QUOTATION_SENT,
        first_in_dt=base,
        quote_dt=base + timedelta(seconds=150),
        quote_id="QT-M4",
        quote_status="ISSUED",
        quote_total=Decimal("50000.00"),
        ai_turns=2,
    )
    # Add 4 live Kipps REST sync log rows -> API calls tracked separately; credits stay on 0.35 cr/turn baseline
    for _ in range(4):
        db_session.add(KippsUsageLog(mode="live", action="contact_sync_rest", phone="+919800000004"))
    db_session.commit()

    ov_even = get_dashboard_overview(db=db_session, settings=settings)
    m_even = ov_even["metrics"]
    assert m_even["median_time_to_quote_seconds"] == pytest.approx(60.0)
    assert m_even["quotes_sent"]["total"] == 4
    assert m_even["quotes_sent"]["issued"] == 2
    assert m_even["cost_per_conversation"]["credits_basis"] == "estimated_0.35_per_turn"
    # 8 AI turns / 4 convos = 2.0 avg turns -> 2.0 * 0.35 = 0.70 cr/convo
    assert m_even["cost_per_conversation"]["estimated_kipps_credits_per_convo"] == pytest.approx(0.70)
    assert m_even["cost_per_conversation"]["live_api_calls"] == 4
    assert m_even["cost_per_conversation"]["live_api_calls_per_convo"] == pytest.approx(1.0)
