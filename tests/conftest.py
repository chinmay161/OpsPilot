"""Pytest environment isolation so tests never read live settings or API keys from local `.env`."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
import sys

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import pytest

from app.core.config import Settings, get_settings

_TEST_ENV_DEFAULTS: dict[str, str] = {
    "KIPPS_MODE": "mock",
    "LLM_MODE": "mock",
    "KIPPS_VOICE_ENABLED": "false",
    "KIPPS_API_KEY": "",
    "KIPPS_CRM_SYNC_WEBHOOK_URL": "",
    "KIPPS_FOLLOWUP_WEBHOOK_URL": "",
    "KIPPS_VOICE_WEBHOOK_URL": "",
    "KIPPS_HANDOFF_WEBHOOK_URL": "",
    "KIPPS_DEFAULT_ASSIGNEE_ID": "",
    "OPSPILOT_API_KEY": "",
    "OWNER_PHONE": "",
    "GEMINI_API_KEY": "",
    "GEMINI_API_KEYS": "",
    "GROQ_API_KEY": "",
    "GROQ_API_KEYS": "",
    "OPENAI_API_KEY": "",
    "OPENAI_API_KEYS": "",
    "LLM_MODELS": "gemini/gemini-2.5-flash,openai/gpt-4o-mini",
    "LLM_RETRY_DELAY_SECONDS": "0.0",
}


def pytest_configure(config: pytest.Config) -> None:
    """Disable `.env` loading before test collection imports `app.db.session` or `app.main`."""
    Settings.model_config["env_file"] = None
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _isolate_test_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Reset env vars, disable `.env` overrides, and clear cached settings for every test."""
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for key, value in _TEST_ENV_DEFAULTS.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    try:
        yield
    finally:
        get_settings.cache_clear()
