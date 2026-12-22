"""Tests for non-blocking live Kipps CRM sync and low-latency LLM reasoning/timeout controls."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import httpx
import pytest
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.db.models import ContactMirror, Conversation
import app.db.session as db_session_module
from app.db.session import get_engine, init_db
from app.graph.workflow import _run_deferred_kipps_jobs, run_opspilot_turn
from app.integrations.kipps_client import LiveKippsClient, MockKippsClient
from app.models.schemas import InboundMessageEvent, KippsContact, LeadStage, QualificationResult
from app.services.llm_client import LLMClient


def _make_session_factory(tmp_path, name: str):
    db_file = tmp_path / name
    engine = get_engine(f"sqlite:///{db_file}")
    init_db(target_engine=engine)
    factory = sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )
    return engine, factory


def test_live_crm_update_offloads_kipps_rest_without_blocking(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, TestingSessionLocal = _make_session_factory(tmp_path, "bg_sync.db")
    monkeypatch.setattr(db_session_module, "SessionLocal", TestingSessionLocal)

    remote_started = threading.Event()
    allow_remote_finish = threading.Event()
    remote_done = threading.Event()
    remote_requests: list[dict[str, Any]] = []

    def slow_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"count": 0, "results": []})
        remote_started.set()
        allow_remote_finish.wait(timeout=5.0)
        remote_requests.append(
            {
                "method": request.method,
                "url": str(request.url),
                "json": json.loads(request.content.decode("utf-8")),
            }
        )
        remote_done.set()
        return httpx.Response(201, json={"id": "33333333-3333-3333-3333-333333333333"})

    settings = Settings(
        DATABASE_URL=f"sqlite:///{tmp_path / 'bg_sync.db'}",
        KIPPS_MODE="live",
        LLM_MODE="mock",
        KIPPS_API_BASE_URL="https://backend.kipps.ai",
        KIPPS_API_KEY="test-live-key",
        KIPPS_CRM_SYNC_WEBHOOK_URL="",
        KIPPS_HANDOFF_WEBHOOK_URL="",
    )

    def make_client(db, cfg=None):
        return LiveKippsClient(
            db,
            settings=cfg or settings,
            http_client=httpx.Client(transport=httpx.MockTransport(slow_handler)),
        )

    db = TestingSessionLocal()
    try:
        t0 = time.perf_counter()
        result = run_opspilot_turn(
            db=db,
            event=InboundMessageEvent(
                message_id="async-crm-1",
                phone="9876511122",
                sender_name="Karan",
                text="Need 10 ergonomic chairs.",
            ),
            send_via_kipps=False,
            kipps_client=make_client(db, settings),
            llm_client=LLMClient(settings=settings),
            settings=settings,
            defer_kipps_sync=True,
            kipps_client_factory=make_client,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        # Returned before remote Kipps HTTP finished!
        assert elapsed_ms < 2000.0
        assert not remote_done.is_set()

        # Local Postgres state is committed synchronously
        mirror = db.get(ContactMirror, "+919876511122")
        assert mirror is not None
        contact = KippsContact.model_validate_json(mirror.data_json)
        assert contact.stage == LeadStage.QUOTATION_SENT
        assert contact.custom_fields.get("owner_brief")
        assert contact.custom_fields.get("next_best_action")

        conv = db.query(Conversation).filter_by(phone="+919876511122").one()
        assert conv.stage == LeadStage.QUOTATION_SENT.value
        crm_trace = next(t for t in result["trace"] if t["node"] == "crm_update")
        assert "remote_sync=queued_async" in crm_trace["detail"]

        # Wait for background worker to start, then release it
        assert remote_started.wait(timeout=3.0)
        allow_remote_finish.set()
        assert remote_done.wait(timeout=3.0)
        assert len(remote_requests) == 1
        assert remote_requests[0]["method"] == "POST"
        assert remote_requests[0]["url"] == "https://backend.kipps.ai/api/v1/contacts/contacts/"
    finally:
        allow_remote_finish.set()
        db.close()
        engine.dispose()


def test_escalated_turn_deduplicates_bg_sync_and_logs_failures(
    tmp_path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    engine, TestingSessionLocal = _make_session_factory(tmp_path, "bg_esc.db")
    monkeypatch.setattr(db_session_module, "SessionLocal", TestingSessionLocal)

    rest_writes: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"count": 0, "results": []})
        body = json.loads(request.content.decode("utf-8"))
        rest_writes.append(body)
        return httpx.Response(201, json={"id": "44444444-4444-4444-4444-444444444444"})

    settings = Settings(
        DATABASE_URL=f"sqlite:///{tmp_path / 'bg_esc.db'}",
        KIPPS_MODE="live",
        LLM_MODE="mock",
        KIPPS_API_BASE_URL="https://backend.kipps.ai",
        KIPPS_API_KEY="test-live-key",
        KIPPS_DEFAULT_ASSIGNEE_ID="owner-uuid-123",
        KIPPS_CRM_SYNC_WEBHOOK_URL="",
        KIPPS_HANDOFF_WEBHOOK_URL="",
    )

    def make_client(db, cfg=None):
        return LiveKippsClient(
            db,
            settings=cfg or settings,
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )

    captured_jobs: list[list[dict[str, Any]]] = []

    def capture_dispatch(jobs, cfg, kipps_client_factory=None):
        captured_jobs.append(list(jobs))

    monkeypatch.setattr("app.graph.workflow._dispatch_deferred_kipps_jobs", capture_dispatch)

    db = TestingSessionLocal()
    try:
        result = run_opspilot_turn(
            db=db,
            event=InboundMessageEvent(
                message_id="async-esc-1",
                phone="9876511133",
                sender_name="Priya",
                text="Give me 25% discount on 10 ergonomic chairs",
            ),
            send_via_kipps=False,
            kipps_client=make_client(db, settings),
            llm_client=LLMClient(settings=settings),
            settings=settings,
            defer_kipps_sync=True,
            kipps_client_factory=make_client,
        )
        assert result["escalated"] is True
        assert len(captured_jobs) == 1
        assert [j["kind"] for j in captured_jobs[0]] == ["crm_update", "handoff"]

        # Running the deferred jobs collapses crm_update + handoff into 1 remote REST write
        with caplog.at_level(logging.INFO):
            _run_deferred_kipps_jobs(captured_jobs[0], settings, make_client)
        assert len(rest_writes) == 1
        assert "Needs Human Review" in rest_writes[0]["tags"]
        assert rest_writes[0]["assignee"] == "owner-uuid-123"
        assert any("[KippsBG] task=handoff" in r.getMessage() for r in caplog.records)

        # Errors in background sync are logged cleanly (never raised)
        def failing_factory(bg_db, cfg=None):
            raise RuntimeError("Kipps unreachable")

        with caplog.at_level(logging.ERROR):
            _run_deferred_kipps_jobs(captured_jobs[0], settings, failing_factory)
        assert any("Failed to initialize background Kipps sync session" in r.getMessage() for r in caplog.records)
    finally:
        db.close()
        engine.dispose()


def test_mock_mode_remains_synchronous_even_with_defer_flag(tmp_path) -> None:
    engine, TestingSessionLocal = _make_session_factory(tmp_path, "mock_sync.db")
    db = TestingSessionLocal()
    try:
        settings = Settings(
            DATABASE_URL=f"sqlite:///{tmp_path / 'mock_sync.db'}",
            KIPPS_MODE="mock",
            LLM_MODE="mock",
        )
        result = run_opspilot_turn(
            db=db,
            event=InboundMessageEvent(
                message_id="mock-sync-1",
                phone="9876511144",
                sender_name="Vikram",
                text="Do you have ergonomic chairs in stock?",
            ),
            send_via_kipps=False,
            kipps_client=MockKippsClient(db, settings=settings),
            llm_client=LLMClient(settings=settings),
            settings=settings,
            defer_kipps_sync=True,
        )
        crm_trace = next(t for t in result["trace"] if t["node"] == "crm_update")
        assert "remote_sync=queued_async" not in crm_trace["detail"]
        assert db.get(ContactMirror, "+919876511144") is not None
    finally:
        db.close()
        engine.dispose()


def test_llm_client_reasoning_effort_low_default_timeout_and_fallback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        LLM_MODE="live",
        LLM_MODELS="groq/openai/gpt-oss-120b",
        GROQ_API_KEYS="groq-test-key",
        LLM_KEY_RETRIES=0,
    )
    assert settings.LLM_TIMEOUT_SECONDS == 4.0

    client = LLMClient(settings=settings)
    seen_kwargs: list[dict[str, Any]] = []

    def ok_completion(model: str, messages: list[dict[str, str]], **kwargs: Any):
        seen_kwargs.append(dict(kwargs))
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content='{"language": "en", "intent": "PRODUCT_ENQUIRY", "confidence": 0.9, "lead_score": 70}'
                    )
                )
            ]
        )

    monkeypatch.setattr("litellm.completion", ok_completion)

    with caplog.at_level(logging.INFO):
        qual = client.complete_json(
            "Qualify",
            "Chairs?",
            QualificationResult,
            task="analyze_and_qualify",
            reasoning_effort="low",
            max_tokens=768,
        )
    assert qual.intent.value == "PRODUCT_ENQUIRY"
    assert seen_kwargs[0]["reasoning_effort"] == "low"
    assert seen_kwargs[0]["allowed_openai_params"] == ["reasoning_effort"]
    assert seen_kwargs[0]["response_format"] == {"type": "json_object"}
    assert seen_kwargs[0]["num_retries"] == 0
    assert seen_kwargs[0]["max_retries"] == 0
    assert seen_kwargs[0]["max_tokens"] == 768
    assert seen_kwargs[0]["timeout"] == 4.0
    assert settings.LLM_KEY_RETRIES == 0
    assert any(
        "[LLM] task=analyze_and_qualify model=groq/openai/gpt-oss-120b attempt=1 elapsed_ms="
        in r.getMessage()
        for r in caplog.records
    )

    # 404 NotFoundError skips remaining keys on that dead model immediately and cools it down
    class NotFoundError(Exception):
        status_code = 404

    now = [1000.0]
    nf_calls: list[str] = []

    def dead_model_then_groq(model: str, messages: list[dict[str, str]], **kwargs: Any):
        nf_calls.append(model)
        if model == "gemini/gemini-2.5-flash":
            raise NotFoundError("This model models/gemini-2.5-flash is no longer available")
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Groq OK"))]
        )

    nf_settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        LLM_MODE="live",
        LLM_MODELS="gemini/gemini-2.5-flash,groq/openai/gpt-oss-120b",
        GEMINI_API_KEYS="g1,g2,g3",
        GROQ_API_KEYS="gr1",
        LLM_KEY_RETRIES=1,
        LLM_RETRY_DELAY_SECONDS=0.0,
    )
    nf_client = LLMClient(settings=nf_settings, clock=lambda: now[0])
    monkeypatch.setattr("litellm.completion", dead_model_then_groq)
    assert nf_client.complete_text("Sys", "Ping") == "Groq OK"
    assert nf_calls == ["gemini/gemini-2.5-flash", "groq/openai/gpt-oss-120b"]
    # Next turn skips dead gemini model completely
    nf_calls.clear()
    assert nf_client.complete_text("Sys", "Ping 2") == "Groq OK"
    assert nf_calls == ["groq/openai/gpt-oss-120b"]

    # Provider rejecting reasoning_effort falls back cleanly and caches the model
    class UnsupportedParamsError(Exception):
        status_code = 400

    fallback_calls: list[dict[str, Any]] = []

    def reject_reasoning(model: str, messages: list[dict[str, str]], **kwargs: Any):
        fallback_calls.append(dict(kwargs))
        if "reasoning_effort" in kwargs:
            raise UnsupportedParamsError("Unsupported parameter: reasoning_effort")
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Fallback OK"))]
        )

    client2 = LLMClient(settings=settings)
    monkeypatch.setattr("litellm.completion", reject_reasoning)

    out1 = client2.complete_text(
        "Sys",
        "Hi",
        task="compose_reply",
        reasoning_effort="low",
        max_tokens=600,
    )
    assert out1 == "Fallback OK"
    assert "reasoning_effort" in fallback_calls[0]
    assert "reasoning_effort" not in fallback_calls[1]
    assert "response_format" not in fallback_calls[0]
    assert "response_format" not in fallback_calls[1]

    # Second call on the same model skips reasoning_effort directly (no wasted round-trip)
    fallback_calls.clear()
    out2 = client2.complete_text(
        "Sys",
        "Hi again",
        task="compose_reply",
        reasoning_effort="low",
        max_tokens=600,
    )
    assert out2 == "Fallback OK"
    assert len(fallback_calls) == 1
    assert "reasoning_effort" not in fallback_calls[0]


def test_kipps_caller_fallback_fails_fast_and_skips_when_phone_valid_or_local(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient
    import app.main as main_module
    from app.core.config import get_settings

    engine, TestingSessionLocal = _make_session_factory(tmp_path, "fallback_fast.db")
    monkeypatch.setattr(db_session_module, "engine", engine)
    monkeypatch.setattr(db_session_module, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(main_module, "init_db", lambda: init_db(target_engine=engine))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{(tmp_path / 'fallback_fast.db').as_posix()}")
    monkeypatch.setenv("KIPPS_MODE", "live")
    monkeypatch.setenv("KIPPS_API_KEY", "kipps-test-key")
    monkeypatch.setenv("LLM_MODE", "mock")
    monkeypatch.setenv("OPSPILOT_API_KEY", "")
    get_settings.cache_clear()

    # 1. Hanging primary fallback uses <=4.0s timeout and does NOT chain contacts list fallback
    seen_timeouts: list[tuple[str, Any]] = []

    def timeout_get(url: str, headers=None, params=None, timeout=None):
        seen_timeouts.append((url, timeout))
        raise httpx.ReadTimeout("The read operation timed out")

    with TestingSessionLocal() as db:
        live = LiveKippsClient(db, settings=get_settings())
        monkeypatch.setattr(live, "_http_get", timeout_get)
        assert live.resolve_recent_whatsapp_caller(text="hello") is None
        assert len(seen_timeouts) == 1
        assert "/integrations/whatsapp-conversation-by-number/" in seen_timeouts[0][0]
        assert float(seen_timeouts[0][1]) <= 4.0

        # 2. Brand-new phone with local_only=True skips remote GET completely
        seen_timeouts.clear()
        assert live.get_contact_by_phone("+919876599999", local_only=True) is None
        assert len(seen_timeouts) == 0

    # 3. Valid phone on POST /api/v1/ops/process skips caller fallback completely
    route_http_calls: list[str] = []

    def no_fallback_handler(request: httpx.Request) -> httpx.Response:
        route_http_calls.append(str(request.url))
        return httpx.Response(200, json={"results": []})

    def make_client(db, settings=None):
        return LiveKippsClient(
            db,
            settings=settings or get_settings(),
            http_client=httpx.Client(transport=httpx.MockTransport(no_fallback_handler)),
        )

    monkeypatch.setattr("app.api.routes.get_kipps_client", make_client)
    monkeypatch.setattr("app.graph.workflow._dispatch_deferred_kipps_jobs", lambda *a, **k: None)

    try:
        with TestClient(main_module.app) as client:
            resp = client.post(
                "/api/v1/ops/process",
                json={
                    "message_id": "valid-phone-1",
                    "phone": "+919152792707",
                    "sender_name": "Chinmay",
                    "text": "Need 5 ergonomic chairs",
                },
            )
            assert resp.status_code == 200
            assert route_http_calls == []

            # 4. Placeholder phone resolves from local Postgres Conversation/ContactMirror with 0 HTTP calls
            resp2 = client.post(
                "/api/v1/ops/process",
                json={
                    "message_id": "local-fb-1",
                    "phone": "+919876543210",
                    "sender_name": "Customer",
                    "text": "Need 5 ergonomic chairs",
                },
            )
            assert resp2.status_code == 200
            assert resp2.json()["contact"]["phone"] == "+919152792707"
            assert route_http_calls == []
    finally:
        get_settings.cache_clear()
        engine.dispose()


def test_missing_phone_local_name_and_5min_active_conversation_fallbacks(
    tmp_path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from datetime import datetime, timedelta, timezone
    from fastapi.testclient import TestClient
    import app.main as main_module
    from app.core.config import get_settings

    engine, TestingSessionLocal = _make_session_factory(tmp_path, "empty_phone_fb.db")
    monkeypatch.setattr(db_session_module, "engine", engine)
    monkeypatch.setattr(db_session_module, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(main_module, "init_db", lambda: init_db(target_engine=engine))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{(tmp_path / 'empty_phone_fb.db').as_posix()}")
    monkeypatch.setenv("KIPPS_MODE", "live")
    monkeypatch.setenv("KIPPS_API_KEY", "kipps-test-key")
    monkeypatch.setenv("LLM_MODE", "mock")
    monkeypatch.setenv("OPSPILOT_API_KEY", "")
    get_settings.cache_clear()

    http_calls: list[str] = []

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        http_calls.append(str(request.url))
        raise httpx.ReadTimeout("The read operation timed out")

    def make_client(db, settings=None):
        return LiveKippsClient(
            db,
            settings=settings or get_settings(),
            http_client=httpx.Client(transport=httpx.MockTransport(timeout_handler)),
        )

    monkeypatch.setattr("app.api.routes.get_kipps_client", make_client)
    monkeypatch.setattr("app.graph.workflow._dispatch_deferred_kipps_jobs", lambda *a, **k: None)

    try:
        with TestClient(main_module.app) as client:
            # A. Mock mode stays strict -> 422 on missing phone
            monkeypatch.setenv("KIPPS_MODE", "mock")
            get_settings.cache_clear()
            r_mock = client.post(
                "/api/v1/ops/process",
                json={"message_id": "mock-miss-1", "phone": "", "text": "Hello"},
            )
            assert r_mock.status_code == 422

            # Switch back to live mode
            monkeypatch.setenv("KIPPS_MODE", "live")
            get_settings.cache_clear()

            # B. 0 active conversations & Kipps REST timeout -> 422
            r_zero = client.post(
                "/api/v1/ops/process",
                json={"message_id": "live-zero-1", "phone": "", "text": "Any update?"},
            )
            assert r_zero.status_code == 422

            # Seed 1 unique ContactMirror + recent Conversation (2 min ago)
            now = datetime.now(timezone.utc)
            with TestingSessionLocal() as db:
                db.add(
                    ContactMirror(
                        phone="+919152792707",
                        kipps_contact_id="kipps-uuid-chinmay",
                        data_json=KippsContact(
                            phone="+919152792707",
                            name="Chinmay Joshi",
                            stage=LeadStage.QUOTATION_SENT,
                        ).model_dump_json(),
                    )
                )
                db.add(
                    Conversation(
                        id="conv_active_1",
                        phone="+919152792707",
                        stage=LeadStage.QUOTATION_SENT.value,
                        language="en",
                        messages_json=json.dumps([{"role": "user", "text": "Need desks"}]),
                        trace_json="[]",
                        escalated=False,
                        updated_at=now - timedelta(minutes=2),
                    )
                )
                db.commit()

            # C. Missing phone with matching customer_name resolves locally with 0 HTTP calls
            http_calls.clear()
            r_name = client.post(
                "/api/v1/ops/process",
                json={
                    "message_id": "live-name-1",
                    "phone": "",
                    "customer_name": "chinmay joshi",
                    "text": "Unrelated follow-up text",
                },
            )
            assert r_name.status_code == 200
            assert r_name.json()["contact"]["phone"] == "+919152792707"
            assert http_calls == []

            # D. Missing phone + no name/text match + Kipps REST timeout -> resolves unique 5-min active conversation
            http_calls.clear()
            with caplog.at_level(logging.WARNING):
                r_recent = client.post(
                    "/api/v1/ops/process",
                    json={
                        "message_id": "live-recent-1",
                        "phone": "",
                        "text": "Haan confirm karo",
                    },
                )
            assert r_recent.status_code == 200
            assert r_recent.json()["contact"]["phone"] == "+919152792707"
            assert any(
                "Resolved empty Kipps phone via unique 5-min active conversation fallback"
                in rec.getMessage()
                for rec in caplog.records
            )

            # E. >=2 distinct active conversations in last 5 min -> still returns 422
            with TestingSessionLocal() as db:
                db.add(
                    Conversation(
                        id="conv_active_2",
                        phone="+919988776655",
                        stage=LeadStage.QUALIFIED.value,
                        language="en",
                        messages_json=json.dumps([{"role": "user", "text": "Chairs?"}]),
                        trace_json="[]",
                        escalated=False,
                        updated_at=now - timedelta(minutes=1),
                    )
                )
                db.commit()

            r_ambig = client.post(
                "/api/v1/ops/process",
                json={
                    "message_id": "live-ambig-1",
                    "phone": "",
                    "text": "Totally unrelated message",
                },
            )
            assert r_ambig.status_code == 422
    finally:
        get_settings.cache_clear()
        engine.dispose()
