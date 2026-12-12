"""Unit tests for per-provider API key pooling, retry-then-rotate, cooldown stickiness, and secret masking."""

from __future__ import annotations

import logging
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import pytest

from app.core.config import Settings
from app.models.schemas import QualificationResult
from app.services.llm_client import LLMClient, _detect_provider


def test_settings_get_provider_api_keys_merges_trims_and_deduplicates() -> None:
    settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        GEMINI_API_KEYS=" gemini-k1 , gemini-k2 ,\n gemini-k1 , , ",
        GEMINI_API_KEY="gemini-k3",
        GROQ_API_KEYS="groq-k1, groq-k2",
        GROQ_API_KEY="groq-k1",
        OPENAI_API_KEY="openai-k1",
    )

    assert settings.get_provider_api_keys("gemini") == [
        "gemini-k1",
        "gemini-k2",
        "gemini-k3",
    ]
    assert settings.get_provider_api_keys("google") == [
        "gemini-k1",
        "gemini-k2",
        "gemini-k3",
    ]
    assert settings.get_provider_api_keys("groq") == ["groq-k1", "groq-k2"]
    assert settings.get_provider_api_keys("openai") == ["openai-k1"]
    assert settings.get_provider_api_keys("unknown") == []

    assert _detect_provider("gemini/gemini-2.5-flash") == "gemini"
    assert _detect_provider("google/gemini-2.5-pro") == "gemini"
    assert _detect_provider("groq/llama-3.3-70b-versatile") == "groq"
    assert _detect_provider("openai/gpt-4o-mini") == "openai"
    assert _detect_provider("gpt-4o") == "openai"
    assert _detect_provider("anthropic/claude-3-5-sonnet") == "other"


def test_retry_then_rotate_and_cooldown_stickiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        LLM_MODE="live",
        LLM_MODELS="gemini/gemini-2.5-flash,groq/llama-3.3-70b-versatile",
        GEMINI_API_KEYS="gemini-k1,gemini-k2",
        GROQ_API_KEYS="groq-k1",
        LLM_KEY_RETRIES=1,
        LLM_RETRY_DELAY_SECONDS=0.0,
        LLM_KEY_COOLDOWN_SECONDS=60,
    )
    client = LLMClient(settings=settings, clock=lambda: now[0])
    assert client.get_pool_summary() == {"gemini": 2, "groq": 1, "openai": 0}

    calls: list[tuple[str, str]] = []

    def fake_completion(model: str, messages: list[dict[str, str]], **kwargs: Any):
        api_key = kwargs.get("api_key")
        calls.append((model, str(api_key)))
        if api_key == "gemini-k1":
            raise RuntimeError("429 rate limit exceeded")
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="OK from gemini-k2"))]
        )

    monkeypatch.setattr("litellm.completion", fake_completion)

    # Turn 1: gemini-k1 fails twice (initial + 1 retry), rotates to gemini-k2 which succeeds
    out1 = client.complete_text("Sys", "Hello")
    assert out1 == "OK from gemini-k2"
    assert calls == [
        ("gemini/gemini-2.5-flash", "gemini-k1"),
        ("gemini/gemini-2.5-flash", "gemini-k1"),
        ("gemini/gemini-2.5-flash", "gemini-k2"),
    ]
    assert client.last_model_used == "gemini/gemini-2.5-flash"
    assert client.last_used_route == ("gemini/gemini-2.5-flash", "gemini#2")

    # Immediate Turn 2: cooled-down gemini-k1 is skipped and sticky gemini-k2 is tried first
    calls.clear()
    out2 = client.complete_text("Sys", "Hello again")
    assert out2 == "OK from gemini-k2"
    assert calls == [("gemini/gemini-2.5-flash", "gemini-k2")]


def test_all_keys_exhausted_switches_to_next_model_and_rotates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        LLM_MODE="live",
        LLM_MODELS="gemini/gemini-2.5-flash,groq/llama-3.3-70b-versatile",
        GEMINI_API_KEYS="gemini-k1,gemini-k2",
        GROQ_API_KEYS="groq-k1,groq-k2",
        LLM_KEY_RETRIES=1,
        LLM_RETRY_DELAY_SECONDS=0.0,
        LLM_KEY_COOLDOWN_SECONDS=60,
    )
    client = LLMClient(settings=settings)
    calls: list[tuple[str, str]] = []

    def fake_completion(model: str, messages: list[dict[str, str]], **kwargs: Any):
        api_key = str(kwargs.get("api_key"))
        calls.append((model, api_key))
        if api_key in ("gemini-k1", "gemini-k2", "groq-k1"):
            raise TimeoutError("Transient upstream failure")
        return {
            "choices": [
                {
                    "message": {
                        "content": '{"language": "en", "intent": "PRODUCT_ENQUIRY", "confidence": 0.9, "lead_score": 75}'
                    }
                }
            ]
        }

    monkeypatch.setattr("litellm.completion", fake_completion)

    qual = client.complete_json("Qualify", "Need office chairs", QualificationResult)
    assert qual.intent.value == "PRODUCT_ENQUIRY"
    assert client.last_model_used == "groq/llama-3.3-70b-versatile"
    assert client.last_used_route == ("groq/llama-3.3-70b-versatile", "groq#2")
    assert calls == [
        ("gemini/gemini-2.5-flash", "gemini-k1"),
        ("gemini/gemini-2.5-flash", "gemini-k1"),
        ("gemini/gemini-2.5-flash", "gemini-k2"),
        ("gemini/gemini-2.5-flash", "gemini-k2"),
        ("groq/llama-3.3-70b-versatile", "groq-k1"),
        ("groq/llama-3.3-70b-versatile", "groq-k1"),
        ("groq/llama-3.3-70b-versatile", "groq-k2"),
    ]


def test_auth_error_401_rotates_immediately_without_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class AuthenticationError(Exception):
        status_code = 401

    settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        LLM_MODE="live",
        LLM_MODELS="gemini/gemini-2.5-flash",
        GEMINI_API_KEYS="gemini-k1,gemini-k2",
        LLM_KEY_RETRIES=2,
        LLM_RETRY_DELAY_SECONDS=0.0,
    )
    client = LLMClient(settings=settings)
    calls: list[str] = []

    def fake_completion(model: str, messages: list[dict[str, str]], **kwargs: Any):
        api_key = str(kwargs.get("api_key"))
        calls.append(api_key)
        if api_key == "gemini-k1":
            raise AuthenticationError("401 Incorrect API key")
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Recovered on k2"))]
        )

    monkeypatch.setattr("litellm.completion", fake_completion)

    out = client.complete_text("Sys", "Ping")
    assert out == "Recovered on k2"
    # gemini-k1 attempted ONCE (no wasted retries on 401), then rotated immediately to gemini-k2
    assert calls == ["gemini-k1", "gemini-k2"]


def test_secret_safety_never_leaks_keys_in_errors_or_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    secret_g1 = "AIzaSySecretGeminiKeyOne111"
    secret_o1 = "sk-proj-SecretOpenAIKeyTwo222"

    settings = Settings(
        DATABASE_URL="sqlite:///:memory:",
        LLM_MODE="live",
        LLM_MODELS="gemini/gemini-2.5-flash,openai/gpt-4o-mini",
        GEMINI_API_KEYS=secret_g1,
        OPENAI_API_KEYS=secret_o1,
        LLM_KEY_RETRIES=0,
        LLM_RETRY_DELAY_SECONDS=0.0,
    )
    client = LLMClient(settings=settings)

    def fake_completion(model: str, messages: list[dict[str, str]], **kwargs: Any):
        api_key = str(kwargs.get("api_key"))
        raise RuntimeError(f"401 Unauthorized for key {api_key}")

    monkeypatch.setattr("litellm.completion", fake_completion)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(RuntimeError) as exc_info:
            client.complete_text("Sys", "Ping")

    err_text = str(exc_info.value)
    assert secret_g1 not in err_text
    assert secret_o1 not in err_text
    assert "[REDACTED]" in err_text
    assert "gemini/gemini-2.5-flash" in err_text
    assert "openai/gpt-4o-mini" in err_text

    all_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert secret_g1 not in all_logs
    assert secret_o1 not in all_logs
