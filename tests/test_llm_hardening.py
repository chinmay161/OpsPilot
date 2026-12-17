"""Phase 6 unit tests: live LLM JSON extraction, coercion, enum normalization, and attempt-1 resilience."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import pytest

from app.core.config import Settings
from app.graph.workflow import build_opspilot_graph
from app.models.schemas import Intent, Priority, QualificationResult
from app.services.llm_client import LLMClient


def test_extract_json_string_from_fences_and_surrounding_prose() -> None:
    fenced = "Sure, here is the JSON:\n```json\n{\"intent\": \"BULK_PURCHASE\", \"note\": \"ok {braces}\"}\n```\nHope that helps!"
    extracted = LLMClient._extract_json_string(fenced)
    parsed = json.loads(extracted)
    assert parsed["intent"] == "BULK_PURCHASE"
    assert parsed["note"] == "ok {braces}"

    prose_only = 'Analysis complete -> {"language": "hi", "lead_score": 88} <- end of output.'
    extracted_prose = LLMClient._extract_json_string(prose_only)
    assert json.loads(extracted_prose) == {"language": "hi", "lead_score": 88}


def test_enum_normalization_for_intents_and_priority() -> None:
    assert LLMClient._normalize_intent_value("Bulk Purchase") == Intent.BULK_PURCHASE.value
    assert LLMClient._normalize_intent_value("discount-request") == Intent.DISCOUNT_REQUEST.value
    assert LLMClient._normalize_intent_value("inventory inquiry") == Intent.INVENTORY_ENQUIRY.value
    assert LLMClient._normalize_intent_value("totally_unknown_intent") == Intent.GENERAL_SUPPORT.value

    assert LLMClient._normalize_priority_value("High") == Priority.HIGH.value
    assert LLMClient._normalize_priority_value("low") == Priority.LOW.value
    assert LLMClient._normalize_priority_value("invalid") == Priority.MEDIUM.value


def test_coercion_for_budget_confidence_lead_score_and_language() -> None:
    assert LLMClient._coerce_budget_inr("₹1,50,000") == 150000
    assert LLMClient._coerce_budget_inr("1,50,000 INR") == 150000
    assert LLMClient._coerce_budget_inr("150000.0") == 150000
    assert LLMClient._coerce_budget_inr("2.5 lakh") == 250000
    assert LLMClient._coerce_budget_inr("not specified") is None

    assert LLMClient._coerce_confidence(94) == pytest.approx(0.94)
    assert LLMClient._coerce_confidence("0.92") == pytest.approx(0.92)
    assert LLMClient._coerce_confidence("87%") == pytest.approx(0.87)
    assert LLMClient._coerce_confidence(1.5) == pytest.approx(0.015)

    assert LLMClient._coerce_lead_score("85.4") == 85
    assert LLMClient._coerce_lead_score(120) == 100
    assert LLMClient._coerce_lead_score(-5) == 0

    assert LLMClient._normalize_language_value("Hindi") == "hi"
    assert LLMClient._normalize_language_value("hi-IN") == "hi"
    assert LLMClient._normalize_language_value("mr-IN") == "mr"
    assert LLMClient._normalize_language_value("Marathi") == "mr"
    assert LLMClient._normalize_language_value("en-IN") == "en"
    assert LLMClient._normalize_language_value("English") == "en"


def test_complete_json_live_mode_handles_messy_fenced_json_on_attempt_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        LLM_MODE="live",
        LLM_MODELS="gemini/gemini-2.5-flash,openai/gpt-4o-mini",
    )
    client = LLMClient(settings=settings)
    calls = 0

    messy_payload = json.dumps(
        {
            "language": "Hindi",
            "intent": "Bulk Purchase",
            "secondary_intents": ["discount-request", "unknown-extra"],
            "budget_inr": "₹1,50,000",
            "priority": "High",
            "confidence": 94,
            "lead_score": "88.6",
            "next_best_action": "Generate bulk quote",
        }
    )

    def fake_completion(model: str, messages: list[dict[str, str]], **kwargs: Any):
        nonlocal calls
        calls += 1
        return {
            "choices": [
                {
                    "message": {
                        "content": f"Here is your qualification result:\n```json\n{messy_payload}\n```\nDone!"
                    }
                }
            ]
        }

    monkeypatch.setattr("litellm.completion", fake_completion)

    qual = client.complete_json("Qualify", "25 chairs in Hindi", QualificationResult)
    assert calls == 1  # Succeeded on attempt 1 without retry!
    assert client.last_model_used == "gemini/gemini-2.5-flash"
    assert qual.language == "hi"
    assert qual.intent == Intent.BULK_PURCHASE
    assert qual.secondary_intents == [Intent.DISCOUNT_REQUEST, Intent.GENERAL_SUPPORT]
    assert qual.budget_inr == 150000
    assert qual.priority == Priority.HIGH
    assert qual.confidence == pytest.approx(0.94)
    assert qual.lead_score == 89
    assert qual.extracted_entities == {}
    assert qual.needs_escalation is False
    assert qual.escalation_reason is None


def test_compose_reply_normalizes_markdown_bold_to_whatsapp_bold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        LLM_MODE="mock",
    )
    client = LLMClient(settings=settings)
    monkeypatch.setattr(
        client,
        "complete_text",
        lambda system_prompt, user_prompt: (
            "Hello **Aarav**!\n"
            "Your quote for **ErgoChair Pro** is **₹2,50,000**.\n"
            "Status: *confirmed*."
        ),
    )

    compiled = build_opspilot_graph(db=None, llm_client=client, settings=settings)
    result = compiled.nodes["compose_reply"].invoke(
        {
            "event": {"text": "Send quote for 25 ErgoChair Pro"},
            "qualification": {"language": "en", "intent": Intent.BULK_PURCHASE.value},
            "contact": {"name": "Aarav"},
            "business_action_result": {"quote_id": "QT-001", "total_inr": 250000},
            "history": [],
            "trace": [],
        }
    )

    reply = result["reply_text"]
    assert "**" not in reply
    assert "*Aarav*" in reply
    assert "*ErgoChair Pro*" in reply
    assert "*₹2,50,000*" in reply
    assert "*confirmed*" in reply
