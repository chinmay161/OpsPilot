"""Unit tests for Roman script mirroring, 45-message multilingual eval, and CRM compatibility."""

from __future__ import annotations

from pathlib import Path
import sys

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.db.session import get_engine, init_db
from app.graph.workflow import build_opspilot_graph, run_opspilot_turn
from app.integrations.kipps_client import MockKippsClient
from app.models.schemas import InboundMessageEvent, Intent
from app.services.language_service import (
    contains_devanagari,
    crm_base_language,
    detect_language_and_script,
)
from app.services.llm_client import LLMClient
from evals.run_language_eval import run_language_eval


@pytest.fixture()
def db_session(tmp_path):
    engine = get_engine(f"sqlite:///{tmp_path / 'lang_script.db'}")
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


def test_detect_language_and_script_all_5_buckets() -> None:
    assert detect_language_and_script("Send me a quote for 15 standing desks.") == "en"
    assert detect_language_and_script("मुझे 20 कुर्सियों के लिए कोटेशन भेजिए।") == "hi"
    assert detect_language_and_script("Mujhe 20 chairs ka quotation bhejo please.") == "hi_latn"
    assert detect_language_and_script("मला 15 खुर्च्यांचे कोटेशन पाठवा.") == "mr"
    assert detect_language_and_script("Mala 15 khurchya che quotation pathva.") == "mr_latn"


def test_45_message_language_eval_passes_offline() -> None:
    report = run_language_eval(report_path=None, live_llm=False)
    assert report["total"] == 45
    assert set(report["buckets"].keys()) == {"en", "hi", "hi_latn", "mr", "mr_latn"}
    for bucket, stats in report["buckets"].items():
        assert stats["total"] == 9, f"Expected 9 cases for {bucket}"
    mismatches = [r for r in report["results"] if not r["passed"]]
    assert not mismatches, f"Language mismatches: {mismatches}"
    assert report["correct"] == 45


def test_compose_reply_prompts_mirror_roman_and_devanagari_scripts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(DATABASE_URL="sqlite:///:memory:", LLM_MODE="mock", KIPPS_MODE="mock")
    llm = LLMClient(settings=settings)
    captured: dict[str, tuple[str, str]] = {}

    for lang_code, sample_msg, expect_latin in (
        ("hi_latn", "Mujhe 10 ergonomic chairs ka quote chahiye", True),
        ("mr_latn", "Mala 10 ergonomic khurchya che quotation pathva", True),
        ("hi", "मुझे 10 कुर्सियों का कोटेशन चाहिए", False),
        ("mr", "मला 10 खुर्च्यांचे कोटेशन पाहिजे", False),
    ):
        def fake_complete_text(sys_prompt: str, usr_prompt: str, _lang: str = lang_code) -> str:
            captured[_lang] = (sys_prompt, usr_prompt)
            return "ok"

        monkeypatch.setattr(llm, "complete_text", fake_complete_text)
        compiled = build_opspilot_graph(db=None, llm_client=llm, settings=settings)
        compiled.nodes["compose_reply"].invoke(
            {
                "event": {"text": sample_msg},
                "qualification": {"language": lang_code, "intent": Intent.BULK_PURCHASE.value},
                "contact": {"name": "Customer"},
                "business_action_result": {},
                "history": [],
                "trace": [],
            }
        )
        sys_p, usr_p = captured[lang_code]
        assert f"Target language: {lang_code}" in usr_p
        if expect_latin:
            assert "Script: latin" in usr_p
            assert "Do NOT use Devanagari" in sys_p
        else:
            assert "Script: devanagari" in usr_p
            assert "Devanagari script" in sys_p


def test_roman_hinglish_and_marathi_keep_crm_tags_compatible_and_mock_reply_latin(
    db_session,
) -> None:
    settings = Settings(DATABASE_URL="sqlite:///:memory:", LLM_MODE="mock", KIPPS_MODE="mock")
    kipps = MockKippsClient(db_session, settings=settings)
    llm = LLMClient(settings=settings)

    res_hl = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="lang-hl-1",
            phone="+919866001122",
            sender_name="Rahul",
            text="Mujhe 15 standing desks ka quotation bhejo please.",
        ),
        send_via_kipps=False,
        kipps_client=kipps,
        llm_client=llm,
        settings=settings,
    )
    assert res_hl["language"] == "hi_latn"
    assert not contains_devanagari(res_hl["reply_text"])
    assert "Lang:HI" in res_hl["contact"]["tags"]
    assert res_hl["contact"]["custom_fields"]["last_language"] == "hi"
    assert res_hl["contact"]["custom_fields"]["last_script"] == "latin"

    res_ml = run_opspilot_turn(
        db=db_session,
        event=InboundMessageEvent(
            message_id="lang-ml-1",
            phone="+919866003344",
            sender_name="Sneha",
            text="Mala 15 khurchya che quotation pathva.",
        ),
        send_via_kipps=False,
        kipps_client=kipps,
        llm_client=llm,
        settings=settings,
    )
    assert res_ml["language"] == "mr_latn"
    assert not contains_devanagari(res_ml["reply_text"])
    assert "Lang:MR" in res_ml["contact"]["tags"]
    assert res_ml["contact"]["custom_fields"]["last_language"] == "mr"
    assert res_ml["contact"]["custom_fields"]["last_script"] == "latin"

    assert crm_base_language("hi_latn") == "hi"
    assert crm_base_language("mr_latn") == "mr"
    assert crm_base_language("en") == "en"
