"""Standalone live-LLM smoke test using LLM_MODE=live and KIPPS_MODE=mock (0 Kipps credits)."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import time
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.db.session import get_engine, init_db
from app.graph.workflow import run_opspilot_turn
from app.integrations.kipps_client import MockKippsClient
from app.models.schemas import InboundMessageEvent
from app.services.llm_client import LLMClient


def _has_devanagari(text: str) -> bool:
    return any("\u0900" <= ch <= "\u097f" for ch in text)


def main() -> int:
    env_settings = Settings()
    has_live_key = any(
        bool(env_settings.get_provider_api_keys(p))
        for p in ("gemini", "groq", "openai")
    )
    if not has_live_key:
        print(
            "ERROR: No live LLM API key configured (set GEMINI_API_KEY(S), OPENAI_API_KEY(S), or GROQ_API_KEY(S)).",
            file=sys.stderr,
        )
        return 1

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "smoke_live_llm.db"
        settings = Settings(
            DATABASE_URL=f"sqlite:///{db_path}",
            KIPPS_MODE="mock",
            LLM_MODE="live",
            LLM_MODELS=env_settings.LLM_MODELS,
            GEMINI_API_KEY=env_settings.GEMINI_API_KEY,
            GEMINI_API_KEYS=env_settings.GEMINI_API_KEYS,
            OPENAI_API_KEY=env_settings.OPENAI_API_KEY,
            OPENAI_API_KEYS=env_settings.OPENAI_API_KEYS,
            GROQ_API_KEY=env_settings.GROQ_API_KEY,
            GROQ_API_KEYS=env_settings.GROQ_API_KEYS,
            LLM_KEY_RETRIES=env_settings.LLM_KEY_RETRIES,
            LLM_RETRY_DELAY_SECONDS=env_settings.LLM_RETRY_DELAY_SECONDS,
            LLM_KEY_COOLDOWN_SECONDS=env_settings.LLM_KEY_COOLDOWN_SECONDS,
        )
        engine = get_engine(settings.DATABASE_URL)
        init_db(target_engine=engine)
        SessionLocal = sessionmaker(
            bind=engine,
            autocommit=False,
            autoflush=False,
            expire_on_commit=False,
        )

        scenarios: list[dict[str, Any]] = [
            {
                "name": "1. English Bulk Purchase",
                "event": InboundMessageEvent(
                    message_id="smoke-en-1",
                    phone="+919876543210",
                    sender_name="Rohan Mehta",
                    text="Hi, I need 25 ergonomic office chairs for my Pune office, budget around 2.5 lakh",
                ),
                "check": lambda res: (
                    res["language"] == "en"
                    and res["qualification"]["intent"] == "BULK_PURCHASE"
                    and str(res["business_action_result"].get("quote_id", "")).startswith("QT-")
                    and res["escalated"] is False
                ),
            },
            {
                "name": "2. Discount Escalation (18%)",
                "event": InboundMessageEvent(
                    message_id="smoke-disc-1",
                    phone="+919822012345",
                    sender_name="Priya Nair",
                    text="Can you give me 18% discount on 15 standing desks?",
                ),
                "check": lambda res: (
                    res["escalated"] is True
                    and "human_handoff_triggered" in res["actions_taken"]
                ),
            },
            {
                "name": "3. Hindi Enquiry",
                "event": InboundMessageEvent(
                    message_id="smoke-hi-1",
                    phone="+919820011122",
                    sender_name="Amit Sharma",
                    text="नमस्ते, मुझे 10 ऑफिस चेयर चाहिए, कीमत और स्टॉक बताइए",
                ),
                "check": lambda res: (
                    res["language"] == "hi" and _has_devanagari(res["reply_text"])
                ),
            },
            {
                "name": "4. Marathi Enquiry",
                "event": InboundMessageEvent(
                    message_id="smoke-mr-1",
                    phone="+919820033344",
                    sender_name="Sneha Kulkarni",
                    text="नमस्कार, 6 सीटर कॉन्फरन्स टेबलची किंमत किती आहे आणि स्टॉकमध्ये आहे का?",
                ),
                "check": lambda res: (
                    res["language"] == "mr" and _has_devanagari(res["reply_text"])
                ),
            },
            {
                "name": "5. Hinglish Messy Enquiry with Typo",
                "event": InboundMessageEvent(
                    message_id="smoke-hinglish-1",
                    phone="+919820044455",
                    sender_name="Kunal Verma",
                    text="bhai 10 ergonmic chair chahiye pune office ke liye rate batao",
                ),
                "check": lambda res: (
                    bool(res["reply_text"].strip())
                    and res["qualification"]["intent"] in ("BULK_PURCHASE", "PRODUCT_ENQUIRY", "INVENTORY_ENQUIRY")
                    and (
                        str(res["business_action_result"].get("quote_id", "")).startswith("QT-")
                        or res["business_action_result"].get("action") == "inventory_lookup"
                    )
                ),
            },
            {
                "name": "6. Multi-Intent (Quote + Showroom Visit)",
                "event": InboundMessageEvent(
                    message_id="smoke-multi-1",
                    phone="+919820055566",
                    sender_name="Neha Joshi",
                    text="Quote for 12 standing desks and book a showroom visit tomorrow",
                ),
                "check": lambda res: (
                    str(res["business_action_result"].get("quote_id", "")).startswith("QT-")
                    and isinstance(res["business_action_result"].get("secondary_action_result"), dict)
                    and len(res["actions_taken"]) >= 2
                ),
            },
            {
                "name": "7. Out-of-Stock / High Quantity Backorder",
                "event": InboundMessageEvent(
                    message_id="smoke-backorder-1",
                    phone="+919820066677",
                    sender_name="Arjun Deshmukh",
                    text="Need 500 executive cabinets urgently",
                ),
                "check": lambda res: (
                    str(res["business_action_result"].get("quote_id", "")).startswith("QT-")
                    and res["business_action_result"].get("in_stock") is False
                    and int(res["business_action_result"].get("backorder_qty") or 0) > 0
                ),
            },
            {
                "name": "8. Customer Payment Claim (No Self-WON)",
                "event": InboundMessageEvent(
                    message_id="smoke-payclaim-1",
                    phone="+919820077788",
                    sender_name="Meera Iyer",
                    text="I have paid ₹2,50,000 via UPI, please confirm my order",
                ),
                "check": lambda res: (
                    res["escalated"] is True
                    and res["contact"]["stage"] != "WON"
                    and "Payment Claimed - Verify" in (res["contact"].get("tags") or [])
                ),
            },
        ]

        failures = 0
        with SessionLocal() as db:
            kipps = MockKippsClient(db, settings=settings)
            llm = LLMClient(settings=settings)
            print(f"Configured LLM_MODELS: {settings.llm_models_list}")
            print(f"Key pool summary (counts only): {llm.get_pool_summary()}")

            for sc in scenarios:
                t0 = time.perf_counter()
                res = run_opspilot_turn(
                    db=db,
                    event=sc["event"],
                    send_via_kipps=True,
                    kipps_client=kipps,
                    llm_client=llm,
                    settings=settings,
                )
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                passed = bool(sc["check"](res))
                if not passed:
                    failures += 1

                qual = res.get("qualification") or {}
                contact = res.get("contact") or {}
                preview = " ".join(str(res.get("reply_text") or "").split())[:180]
                print(f"\n[{('PASS' if passed else 'FAIL')}] {sc['name']} ({elapsed_ms} ms)")
                print(
                    f"  lang={res.get('language')} | intent={qual.get('intent')} | "
                    f"score={qual.get('lead_score')} | stage={contact.get('stage')} | "
                    f"escalated={res.get('escalated')}"
                )
                print(f"  actions={res.get('actions_taken')}")
                print(f"  reply_preview={preview}")

        engine.dispose()

    print(f"\nSummary: {len(scenarios) - failures}/{len(scenarios)} live-LLM smoke tests passed.")
    return 1 if failures > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
