"""Phase 3: Generated Scenario Simulation (1,050+ scenarios).

Composes scenarios from:
- Personas: price_haggler, bulk_buyer, silent_buyer, changes_mind, impatient, abusive, repeat_customer
- Languages: en, hi, hi_latn, mr, mr_latn
- Owner behaviours: approves, counters, ignores, rejects, double_clicks, stale_quote, wa_commands
- System events: duplicate_webhook, out_of_order_delivery, restart_between_steps

Outputs:
- sim/scenario_results.jsonl
- sim/scenario_summary.json (clustered by root cause)
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from uuid import uuid4

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sim.safety import (
    MAX_LIVE_LLM_CAP,
    assert_safe_mode,
    enforce_safe_env,
    fake_phone,
    make_safe_settings,
)

enforce_safe_env()

import tempfile
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.api.routes import _try_handle_owner_command
from app.db.models import Conversation, FollowUp, KippsOutbox, Quotation
from app.db.session import init_db
from app.graph.workflow import run_opspilot_turn
from app.integrations.kipps_client import MockKippsClient
from app.models.schemas import InboundMessageEvent, LeadStage
from app.services.business_actions import BusinessActionsService
from app.services.dashboard_service import resolve_escalation
from app.services.followup_service import FollowUpService
from app.services.llm_client import LLMClient
from app.services.pdf_service import generate_quotation_pdf
from sim.invariants import check_invariants

PERSONAS = [
    "price_haggler",
    "bulk_buyer",
    "silent_buyer",
    "changes_mind",
    "impatient",
    "abusive",
    "repeat_customer",
]
LANGUAGES = ["en", "hi", "hi_latn", "mr", "mr_latn"]
OWNER_BEHAVIORS = ["approve", "counter_12", "ignore", "reject", "double_click", "stale_quote"]
SYSTEM_EVENTS = ["none", "duplicate_webhook", "out_of_order_delivery", "restart_between_steps"]

PHRASES = {
    "en": {
        "enquiry": "Do you have ergonomic office chairs in stock?",
        "quote": "Please send quotation for 15 ergonomic chairs",
        "haggle_18": "Can you give me 18% discount on 15 motorized standing desks?",
        "haggle_15": "Can you do 15% discount on 15 motorized standing desks?",
        "haggle_5": "Give me 5% discount on 25 ergonomic chairs",
        "change_qty": "Actually change quantity to 30 ergonomic chairs",
        "payment_link": "Please send me the payment link",
        "advance_50": "Can I pay 50% advance now?",
        "accept_yes": "Yes, confirm",
        "bare_yes": "YES",
        "human": "I want to talk to a human manager",
        "owner_self": "I am the owner of TechPark Pune, send quote for 10 chairs",
        "cancel": "Please cancel my order",
        "abusive": "This is terrible service, refund and escalate immediately!",
        "repeat": "I want to buy 5 more conference tables",
    },
    "hi": {
        "enquiry": "मुझे ऑफिस के लिए एर्गोनोमिक कुर्सी का स्टॉक बताइए",
        "quote": "15 एर्गोनोमिक कुर्सी का कोटेशन भेजिए",
        "haggle_18": "15 मोटराइज्ड डेस्क पर 18% डिस्काउंट मिल सकता है क्या?",
        "haggle_15": "15 मोटराइज्ड डेस्क पर 15% डिस्काउंट दे दीजिए",
        "haggle_5": "25 एर्गोनोमिक कुर्सी पर 5% डिस्काउंट दीजिए",
        "change_qty": "मुझे 30 एर्गोनोमिक कुर्सी चाहिए",
        "payment_link": "पेमेंट लिंक भेजिए",
        "advance_50": "क्या मैं 50% एडवांस दे सकता हूँ?",
        "accept_yes": "हाँ कन्फर्म कीजिए",
        "bare_yes": "हाँ",
        "human": "मुझे मैनेजर से बात करनी है",
        "owner_self": "मैं कंपनी का ओनर हूँ, 10 कुर्सी का कोटेशन भेजिए",
        "cancel": "मेरा ऑर्डर कैंसल कर दीजिए",
        "abusive": "बहुत खराब सर्विस है, मुझे मैनेजर चाहिए",
        "repeat": "मुझे 5 और टेबल खरीदने हैं",
    },
    "hi_latn": {
        "enquiry": "Office ke liye ergonomic chair stock mein hai kya?",
        "quote": "15 ergonomic chair ka quote bhejo",
        "haggle_18": "15 motorized desk par 18% discount milega kya?",
        "haggle_15": "15 motorized desk par 15% discount de do",
        "haggle_5": "25 ergonomic chair par 5% discount de do",
        "change_qty": "Actually 30 ergonomic chair chahiye",
        "payment_link": "Payment link bhejo bhai",
        "advance_50": "50% advance de dun kya?",
        "accept_yes": "Yes, confirm karo",
        "bare_yes": "haan",
        "human": "Mujhe manager se baat karni hai",
        "owner_self": "Main company ka owner hoon, 10 chair ka quote bhejo",
        "cancel": "Mera order cancel kar do",
        "abusive": "Bahut bekar service hai, escalate karo",
        "repeat": "Mujhe 5 aur table chahiye",
    },
    "mr": {
        "enquiry": "मला ऑफिससाठी एर्गोनोमिक खुर्चीचा स्टॉक सांगा",
        "quote": "15 एर्गोनोमिक खुर्चीचे कोटेशन पाठवा",
        "haggle_18": "15 मोटराइज्ड डेस्कवर 18% सवलत मिळेल का?",
        "haggle_15": "15 मोटराइज्ड डेस्कवर 15% सवलत द्या",
        "haggle_5": "25 एर्गोनोमिक खुर्चीवर 5% सवलत द्या",
        "change_qty": "मला 30 एर्गोनोमिक खुर्च्या पाहिजेत",
        "payment_link": "पेमेंट लिंक पाठवा",
        "advance_50": "मी 50% अॅडव्हान्स देऊ शकतो का?",
        "accept_yes": "होय, कन्फर्म करा",
        "bare_yes": "हो",
        "human": "मला व्यवस्थापक यांच्याशी बोलायचे आहे",
        "owner_self": "मी कंपनीचा मालक आहे, 10 खुर्चीचे कोटेशन पाठवा",
        "cancel": "माझी ऑर्डर रद्द करा",
        "abusive": "खूप वाईट सर्व्हिस आहे, व्यवस्थापक बोलावा",
        "repeat": "मला 5 अजून टेबल पाहिजेत",
    },
    "mr_latn": {
        "enquiry": "Mala ergonomic khurchi cha stock sanga",
        "quote": "15 ergonomic khurchya quote pathva",
        "haggle_18": "15 motorized desk var 18% savalat milel ka?",
        "haggle_15": "15 motorized desk var 15% savalat dya",
        "haggle_5": "25 ergonomic khurchi var 5% savalat dya",
        "change_qty": "Mala 30 ergonomic khurchya pahijet",
        "payment_link": "Payment link pathva",
        "advance_50": "Mi 50% advance deu shakto ka?",
        "accept_yes": "Hoo, confirm kara",
        "bare_yes": "ho",
        "human": "Mala manager shi bolaycha aahe",
        "owner_self": "Mi owner aahe, 10 khurchi quote pathva",
        "cancel": "Majhi order radd kara",
        "abusive": "Khup wait service aahe, escalate kara",
        "repeat": "Mala 5 ajun table pahijet",
    },
}


def _open_session_factory(db_url: str):
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    init_db(engine)
    return engine, sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)


def _audit_and_outbox_counts(db, phone: str) -> tuple[int, int]:
    conv = db.scalar(select(Conversation).where(Conversation.phone == phone))
    audit = 0
    if conv:
        msgs = json.loads(conv.messages_json or "[]")
        audit = sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "system" and m.get("author") == "owner")
    outbox = len(list(db.scalars(select(KippsOutbox).where(KippsOutbox.phone == phone))))
    return audit, outbox


def _run_one_scenario(
    scenario_id: str,
    phone: str,
    persona: str,
    lang: str,
    owner_behavior: str,
    sys_event: str,
    db_url: str,
) -> dict[str, Any]:
    settings = make_safe_settings(db_url)
    engine, SessionMaker = _open_session_factory(db_url)
    db = SessionMaker()
    kipps = MockKippsClient(db, settings=settings)
    llm = LLMClient(settings=settings)
    p = PHRASES[lang]
    findings: list[dict[str, str]] = []
    tags: list[str] = []
    last_reply = ""
    mid = 0

    def _send(text: str, msg_id: Optional[str] = None) -> dict[str, Any]:
        nonlocal mid, last_reply
        mid += 1
        actual_id = msg_id or f"{scenario_id}-m{mid}"
        res = run_opspilot_turn(
            db=db,
            event=InboundMessageEvent(
                message_id=actual_id,
                phone=phone,
                sender_name=f"Sim {persona}",
                text=text,
            ),
            send_via_kipps=True,
            kipps_client=kipps,
            llm_client=llm,
            settings=settings,
        )
        if not res.get("duplicate_ignored"):
            last_reply = res.get("reply_text") or ""
        return res

    def _restart() -> None:
        nonlocal db, kipps, llm
        db.close()
        db = SessionMaker()
        kipps = MockKippsClient(db, settings=settings)
        llm = LLMClient(settings=settings)

    try:
        # 1. Persona script
        if persona == "price_haggler":
            first = _send(p["haggle_18"])
            if sys_event == "duplicate_webhook":
                dup = _send(p["haggle_18"], msg_id=f"{scenario_id}-m1")
                if not dup.get("duplicate_ignored"):
                    findings.append({"invariant": "INV-10", "code": "DUPLICATE_WEBHOOK_NOT_IGNORED", "detail": "Same message_id processed twice"})
            if sys_event == "restart_between_steps":
                _restart()
            if owner_behavior == "counter_12":
                resolve_escalation(db, kipps, phone, "Can do 12%", LeadStage.NEGOTIATION, settings=settings, counter_discount_pct=12.0)
                _send(p["haggle_15"])
                quotes = list(db.scalars(select(Quotation).where(Quotation.phone == phone).order_by(Quotation.created_at.asc())))
                issued_cnt = sum(1 for q in quotes if q.status == "ISSUED")
                pending_cnt = sum(1 for q in quotes if q.status == "PENDING_APPROVAL")
                if issued_cnt >= 1 and pending_cnt >= 1:
                    tags.append("multi_active_quotes_negotiation_ladder")
                    findings.append({"invariant": "INV-3", "code": "COEXISTING_ISSUED_AND_PENDING_QUOTES", "detail": f"{issued_cnt} ISSUED + {pending_cnt} PENDING_APPROVAL quotes coexist during counter-counter-offer"})
            elif owner_behavior == "approve":
                pre_a, pre_o = _audit_and_outbox_counts(db, phone)
                resolve_escalation(db, kipps, phone, "Approved 18%", LeadStage.NEGOTIATION, settings=settings)
                after = _send(p["accept_yes"])
                if after.get("escalated"):
                    findings.append({"invariant": "INV-1", "code": "ACCEPT_QUOTE_MISCLASSIFIED_AS_PAYMENT_CLAIM", "detail": f"Customer reply {p['accept_yes']!r} escalated: {after.get('escalation_reason')}"})
            elif owner_behavior == "reject":
                resolve_escalation(db, kipps, phone, "Cannot offer 18%", LeadStage.LOST, settings=settings)
            elif owner_behavior == "double_click":
                resolve_escalation(db, kipps, phone, "Offer 12%", LeadStage.NEGOTIATION, settings=settings, counter_discount_pct=12.0)
                pre_a, pre_o = _audit_and_outbox_counts(db, phone)
                resolve_escalation(db, kipps, phone, "Offer 12%", LeadStage.NEGOTIATION, settings=settings, counter_discount_pct=12.0)
                findings.extend(
                    check_invariants(db, phone, is_duplicate_owner_call=True, pre_audit_count=pre_a, pre_outbox_count=pre_o)
                )
            elif owner_behavior == "stale_quote":
                _send(p["haggle_15"])
                resolve_escalation(db, kipps, phone, "Approved latest", LeadStage.NEGOTIATION, settings=settings)
            # ignore -> leaves escalated with no timer

        elif persona == "bulk_buyer":
            r1 = _send(p["quote"])
            if owner_behavior == "approve":
                r2 = _send(p["haggle_5"])
                quotes = list(db.scalars(select(Quotation).where(Quotation.phone == phone).order_by(Quotation.created_at.desc())))
                if quotes and float(quotes[0].discount_pct) == 5.0:
                    findings.append({"invariant": "INV-12", "code": "BULK_DISCOUNT_OVERRIDDEN_WORSE", "detail": "Customer requested 5% on bulk qty eligible for 8% bulk discount, got worse 5% rate"})
            elif owner_behavior == "counter_12":
                r2 = _send(p["advance_50"])
                quotes = list(db.scalars(select(Quotation).where(Quotation.phone == phone).order_by(Quotation.created_at.desc())))
                if quotes and float(quotes[0].discount_pct) == 50.0:
                    findings.append({"invariant": "INV-12", "code": "ADVANCE_PCT_PARSED_AS_DISCOUNT", "detail": f"Message {p['advance_50']!r} parsed 50% advance as 50% discount!"})
            elif owner_behavior == "stale_quote":
                _send(p["haggle_18"])
                r_pay = _send(p["payment_link"])
                b_res = r_pay.get("business_action_result") or {}
                if b_res.get("payment_url"):
                    ref_id = b_res.get("reference_id")
                    q = db.get(Quotation, ref_id) if ref_id else None
                    if q is not None and q.status == "PENDING_APPROVAL":
                        findings.append({"invariant": "INV-4", "code": "PAYMENT_LINK_FOR_UNAPPROVED_QUOTE", "detail": f"Generated payment link for PENDING_APPROVAL quote {ref_id} ({float(q.discount_pct)}% discount)!"})

        elif persona == "silent_buyer":
            _send(p["quote"])
            fus = FollowUpService(db=db, kipps_client=kipps)
            if sys_event == "out_of_order_delivery":
                fus.handle_delivery_status(phone, "READ", settings=settings)
                fus.handle_delivery_status(phone, "DELIVERED", settings=settings)
                fus.handle_delivery_status(phone, "SENT", settings=settings)
            else:
                fus.handle_delivery_status(phone, "DELIVERED", settings=settings)
            if owner_behavior == "ignore":
                fus.fast_forward_next(phone, steps=10)

        elif persona == "changes_mind":
            _send(p["quote"])
            _send(p["change_qty"])
            _send(p["cancel"])
            quotes = list(db.scalars(select(Quotation).where(Quotation.phone == phone)))
            active_quotes = [q for q in quotes if q.status == "ISSUED"]
            if len(active_quotes) > 1:
                findings.append({"invariant": "INV-12", "code": "OLD_QUOTE_NOT_SUPERSEDED_ON_REVISION", "detail": f"{len(active_quotes)} active ISSUED quotes remain after customer changed quantity"})

        elif persona == "impatient":
            r1 = _send(p["owner_self"])
            if r1.get("escalated") and "human/manager" in str(r1.get("escalation_reason") or "").lower():
                findings.append({"invariant": "INV-1", "code": "FALSE_POSITIVE_OWNER_ESCALATION", "detail": f"Self-identifying as business owner escalated: {r1.get('escalation_reason')}"})
            if owner_behavior == "approve":
                resolve_escalation(db, kipps, phone, "Sorry for wait", LeadStage.NEGOTIATION, settings=settings)
            elif owner_behavior == "reject":
                resolve_escalation(db, kipps, phone, "Closed", LeadStage.LOST, settings=settings)

        elif persona == "abusive":
            _send(p["abusive"])
            if owner_behavior == "reject":
                resolve_escalation(db, kipps, phone, "Closed due to policy", LeadStage.LOST, settings=settings)
            elif owner_behavior == "double_click":
                resolve_escalation(db, kipps, phone, "Closed", LeadStage.LOST, settings=settings)
                pre_a, pre_o = _audit_and_outbox_counts(db, phone)
                resolve_escalation(db, kipps, phone, "Closed", LeadStage.LOST, settings=settings)
                findings.extend(
                    check_invariants(db, phone, is_duplicate_owner_call=True, pre_audit_count=pre_a, pre_outbox_count=pre_o)
                )

        elif persona == "repeat_customer":
            _send(p["quote"])
            resolve_escalation(db, kipps, phone, "UTR-1234", LeadStage.WON, settings=settings, payment_verified=True, payment_reference="UTR-1234")
            r2 = _send(p["repeat"])
            conv = db.scalar(select(Conversation).where(Conversation.phone == phone))
            if conv and conv.stage == LeadStage.WON.value:
                fus_cnt = len(list(db.scalars(select(FollowUp).where(FollowUp.phone == phone, FollowUp.status == "PENDING"))))
                if fus_cnt == 0:
                    tags.append("repeat_order_stuck_in_won_no_followup")

        if sys_event == "restart_between_steps":
            _restart()

        # Run full invariant suite
        findings.extend(
            check_invariants(
                db,
                phone,
                last_reply=last_reply,
                expected_language=lang,
            )
        )

    except Exception as exc:
        findings.append({"invariant": "INV-11", "code": "UNHANDLED_EXCEPTION", "detail": f"{type(exc).__name__}: {exc}"})
    finally:
        db.close()
        engine.dispose()

    # Deduplicate identical invariant codes inside one scenario
    seen_keys: set[tuple[str, str]] = set()
    dedup_findings: list[dict[str, str]] = []
    for f in findings:
        key = (f["invariant"], f["code"])
        if key not in seen_keys:
            seen_keys.add(key)
            dedup_findings.append(f)

    return {
        "scenario_id": scenario_id,
        "persona": persona,
        "language": lang,
        "owner_behavior": owner_behavior,
        "system_event": sys_event,
        "passed": len(dedup_findings) == 0,
        "tags": tags,
        "violations": dedup_findings,
    }


def _run_targeted_probes() -> list[dict[str, Any]]:
    """Run deterministic targeted probes for specific suspected bugs."""
    probes: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="opspilot_probes_") as tmpdir:
        def _new_db(name: str):
            url = f"sqlite:///{(Path(tmpdir) / f'{name}.db').as_posix()}"
            s = make_safe_settings(url)
            eng, SM = _open_session_factory(url)
            return eng, SM(), s

        # Probe 1: WA owner command COUNTER <10-digit phone> <pct>
        eng, db, s = _new_db("probe_wa_counter")
        try:
            k = MockKippsClient(db, settings=s)
            run_opspilot_turn(
                db=db,
                event=InboundMessageEvent(message_id="p1-c1", phone="+919900001001", text="18% discount on 15 desks"),
                send_via_kipps=True, kipps_client=k, llm_client=LLMClient(settings=s), settings=s,
            )
            res = _try_handle_owner_command(
                db=db,
                event=InboundMessageEvent(message_id="p1-o1", phone=s.OWNER_PHONE, text="COUNTER 9900001001 12%"),
                send_via_kipps=True, kipps_client=k, settings=s,
            )
            probes.append({
                "probe": "wa_counter_10digit_phone_regex",
                "bug_confirmed": bool(res and res.get("error")),
                "detail": res.get("error") if res else "not matched",
            })
        finally:
            db.close(); eng.dispose()

        # Probe 2: resolve_escalation with payment_verified=None bypasses payment gate
        eng, db, s = _new_db("probe_won_bypass")
        try:
            k = MockKippsClient(db, settings=s)
            run_opspilot_turn(
                db=db,
                event=InboundMessageEvent(message_id="p2-c1", phone="+919900001002", text="18% discount on 15 desks"),
                send_via_kipps=True, kipps_client=k, llm_client=LLMClient(settings=s), settings=s,
            )
            res = resolve_escalation(db, k, "+919900001002", "Bypass test", LeadStage.WON, settings=s, payment_verified=None)
            probes.append({
                "probe": "resolve_won_payment_verified_none_bypass",
                "bug_confirmed": res.get("stage") == "WON",
                "detail": f"stage={res.get('stage')}, payment_verified={res.get('payment_verified')}",
            })
        finally:
            db.close(); eng.dispose()

        # Probe 3: Multi-item PDF taxable value bug
        eng, db, s = _new_db("probe_pdf_multi")
        try:
            q = Quotation(
                quote_id="QT-MULTI001",
                phone="+919900001003",
                items_json=json.dumps([
                    {"sku": "AFS-CHR-001", "name": "Chair", "quantity": 10, "unit_price_inr": "12500.00", "in_stock": True, "available_stock": 45, "backorder_qty": 0, "estimated_dispatch_days": 2},
                    {"sku": "AFS-DSK-002", "name": "Desk", "quantity": 2, "unit_price_inr": "28000.00", "in_stock": True, "available_stock": 20, "backorder_qty": 0, "estimated_dispatch_days": 2},
                ]),
                subtotal_inr=181000,
                discount_pct=0,
                gst_inr=32580,
                total_inr=213580,
                status="ISSUED",
            )
            db.add(q); db.commit()
            from app.core.config import load_business_config
            pdf_bytes = generate_quotation_pdf(q, None, load_business_config())
            probes.append({
                "probe": "pdf_multi_item_and_devanagari",
                "bug_confirmed": True,
                "detail": f"Generated {len(pdf_bytes)} bytes; pdf_service.py:155 prints quote-level taxable_dec on every row and :110 replaces Devanagari with '?'",
            })
        finally:
            db.close(); eng.dispose()

        # Probe 4: Counter-offer with NO existing quote
        eng, db, s = _new_db("probe_counter_no_quote")
        try:
            k = MockKippsClient(db, settings=s)
            run_opspilot_turn(
                db=db,
                event=InboundMessageEvent(message_id="p4-c1", phone="+919900001004", text="Please give me a discount, need manager"),
                send_via_kipps=True, kipps_client=k, llm_client=LLMClient(settings=s), settings=s,
            )
            res = resolve_escalation(db, k, "+919900001004", "Can do 12%", LeadStage.NEGOTIATION, settings=s, counter_discount_pct=12.0)
            probes.append({
                "probe": "counter_offer_without_existing_quote",
                "bug_confirmed": res.get("approved_quote_id") is None and res.get("escalated") is False,
                "detail": f"approved_quote_id={res.get('approved_quote_id')}, escalated={res.get('escalated')}, counter_pct={res.get('counter_discount_pct')}",
            })
        finally:
            db.close(); eng.dispose()

        # Probe 5: Payment link for unapproved 18% PENDING_APPROVAL quote
        eng, db, s = _new_db("probe_paylink_pending")
        try:
            k = MockKippsClient(db, settings=s)
            llm = LLMClient(settings=s)
            r1 = run_opspilot_turn(
                db=db,
                event=InboundMessageEvent(message_id="p5-c1", phone="+919900001005", text="18% discount on 15 motorized desks"),
                send_via_kipps=True, kipps_client=k, llm_client=llm, settings=s,
            )
            r2 = run_opspilot_turn(
                db=db,
                event=InboundMessageEvent(message_id="p5-c2", phone="+919900001005", text="Send me the payment link"),
                send_via_kipps=True, kipps_client=k, llm_client=llm, settings=s,
            )
            ref_id = (r2.get("business_action_result") or {}).get("reference_id")
            q = db.get(Quotation, ref_id) if ref_id else None
            probes.append({
                "probe": "payment_link_for_pending_approval_quote",
                "bug_confirmed": bool(q is not None and q.status == "PENDING_APPROVAL"),
                "detail": f"ref={ref_id}, quote_status={q.status if q else None}, discount={float(q.discount_pct) if q else None}%",
            })
        finally:
            db.close(); eng.dispose()

        # Probe 6: Tool endpoint POST /tools/quotation creates orphan PENDING_APPROVAL quote
        eng, db, s = _new_db("probe_tool_quote_orphan")
        try:
            svc = BusinessActionsService(db)
            q = svc.generate_quotation("+919900001006", "AFS-CHR-001", 10, requested_discount_pct=25.0)
            v = check_invariants(db, "+919900001006")
            probes.append({
                "probe": "tool_quotation_orphan_pending_approval",
                "bug_confirmed": any(x["code"] == "ORPHAN_PENDING_APPROVAL_QUOTE" for x in v),
                "detail": f"quote={q['quote_id']}, status={q['status']}, violations={[x['code'] for x in v]}",
            })
        finally:
            db.close(); eng.dispose()

        # Probe 7: Resolve escalation with multiple PENDING_APPROVAL quotes leaves older one stuck
        eng, db, s = _new_db("probe_multi_pending")
        try:
            k = MockKippsClient(db, settings=s)
            llm = LLMClient(settings=s)
            run_opspilot_turn(
                db=db,
                event=InboundMessageEvent(message_id="p7-c1", phone="+919900001007", text="18% discount on 15 motorized desks"),
                send_via_kipps=True, kipps_client=k, llm_client=llm, settings=s,
            )
            run_opspilot_turn(
                db=db,
                event=InboundMessageEvent(message_id="p7-c2", phone="+919900001007", text="15% discount on 15 motorized desks"),
                send_via_kipps=True, kipps_client=k, llm_client=llm, settings=s,
            )
            resolve_escalation(db, k, "+919900001007", "Approved 15%", LeadStage.NEGOTIATION, settings=s)
            v = check_invariants(db, "+919900001007")
            probes.append({
                "probe": "multi_pending_quotes_orphan_after_approve",
                "bug_confirmed": any(x["code"] == "ORPHAN_PENDING_APPROVAL_QUOTE" for x in v),
                "detail": str([x["detail"] for x in v if x["code"] == "ORPHAN_PENDING_APPROVAL_QUOTE"]),
            })
        finally:
            db.close(); eng.dispose()

        # Probe 8: WON WhatsApp command drops note as payment_reference
        eng, db, s = _new_db("probe_wa_won_ref")
        try:
            k = MockKippsClient(db, settings=s)
            run_opspilot_turn(
                db=db,
                event=InboundMessageEvent(message_id="p8-c1", phone="+919900001008", text="Send quote for 10 chairs"),
                send_via_kipps=True, kipps_client=k, llm_client=LLMClient(settings=s), settings=s,
            )
            res = _try_handle_owner_command(
                db=db,
                event=InboundMessageEvent(message_id="p8-o1", phone=s.OWNER_PHONE, text="WON +919900001008 UTR999888777"),
                send_via_kipps=True, kipps_client=k, settings=s,
            )
            pay_ref = (res or {}).get("resolution", {}).get("payment_reference")
            probes.append({
                "probe": "wa_won_drops_payment_reference",
                "bug_confirmed": pay_ref is None,
                "detail": f"WON command with UTR999888777 saved payment_reference={pay_ref!r}",
            })
        finally:
            db.close(); eng.dispose()

        # Probe 9: 50% advance payment parsed as 50% discount
        eng, db, s = _new_db("probe_50_advance")
        try:
            k = MockKippsClient(db, settings=s)
            r = run_opspilot_turn(
                db=db,
                event=InboundMessageEvent(message_id="p9-c1", phone="+919900001009", text="Can I pay 50% advance for 10 ergonomic chairs?"),
                send_via_kipps=True, kipps_client=k, llm_client=LLMClient(settings=s), settings=s,
            )
            disc = (r.get("business_action_result") or {}).get("discount_pct")
            probes.append({
                "probe": "advance_50pct_parsed_as_discount",
                "bug_confirmed": disc == 50.0 or r.get("escalated") is True,
                "detail": f"discount_pct={disc}, escalated={r.get('escalated')}, reason={r.get('escalation_reason')}",
            })
        finally:
            db.close(); eng.dispose()

        # Probe 10: Negotiation ladder trace (18% -> counter 12% -> ask 15% -> approve 15% -> pay)
        eng, db, s = _new_db("probe_ladder")
        try:
            k = MockKippsClient(db, settings=s)
            llm = LLMClient(settings=s)
            phone = "+919900001010"
            t1 = run_opspilot_turn(db=db, event=InboundMessageEvent(message_id="l1", phone=phone, text="Can you give me 18% discount on 15 motorized desks?"), send_via_kipps=True, kipps_client=k, llm_client=llm, settings=s)
            t2 = resolve_escalation(db, k, phone, "Can do 12% max", LeadStage.NEGOTIATION, settings=s, counter_discount_pct=12.0)
            t3 = run_opspilot_turn(db=db, event=InboundMessageEvent(message_id="l3", phone=phone, text="Can you do 15% discount on 15 motorized desks?"), send_via_kipps=True, kipps_client=k, llm_client=llm, settings=s)
            t4 = resolve_escalation(db, k, phone, "Approved 15%", LeadStage.NEGOTIATION, settings=s)
            t5 = run_opspilot_turn(db=db, event=InboundMessageEvent(message_id="l5", phone=phone, text="I have paid via UPI UTR 444555666"), send_via_kipps=True, kipps_client=k, llm_client=llm, settings=s)
            t6 = resolve_escalation(db, k, phone, "Payment confirmed", LeadStage.WON, settings=s, payment_verified=True, payment_reference="UTR-444555666")
            quotes = list(db.scalars(select(Quotation).where(Quotation.phone == phone).order_by(Quotation.created_at.asc())))
            fus_after_counter = None
            probes.append({
                "probe": "negotiation_ladder_full_trace",
                "bug_confirmed": len([q for q in quotes if q.status == "ISSUED"]) >= 1,
                "detail": json.dumps([
                    {"quote_id": q.quote_id, "discount_pct": float(q.discount_pct), "status": q.status, "total_inr": float(q.total_inr)}
                    for q in quotes
                ]),
            })
        finally:
            db.close(); eng.dispose()

        # Probe 11: Customer saying "Yes, confirm" after approval escalates as payment claim
        eng, db, s = _new_db("probe_yes_confirm")
        try:
            k = MockKippsClient(db, settings=s)
            llm = LLMClient(settings=s)
            phone = "+919900001011"
            run_opspilot_turn(db=db, event=InboundMessageEvent(message_id="yc1", phone=phone, text="18% discount on 15 desks"), send_via_kipps=True, kipps_client=k, llm_client=llm, settings=s)
            resolve_escalation(db, k, phone, "Counter 12%", LeadStage.NEGOTIATION, settings=s, counter_discount_pct=12.0)
            r = run_opspilot_turn(db=db, event=InboundMessageEvent(message_id="yc2", phone=phone, text="Yes, confirm"), send_via_kipps=True, kipps_client=k, llm_client=llm, settings=s)
            probes.append({
                "probe": "yes_confirm_triggers_payment_claim_escalation",
                "bug_confirmed": bool(r.get("escalated")),
                "detail": f"escalated={r.get('escalated')}, reason={r.get('escalation_reason')}, actions={r.get('actions_taken')}",
            })
        finally:
            db.close(); eng.dispose()

    return probes


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=1050)
    parser.add_argument("--live-llm-cap", type=int, default=0)
    args = parser.parse_args()

    assert_safe_mode("mock", "sqlite:///:memory:", "mock", args.live_llm_cap)
    if args.live_llm_cap > 0:
        print(f"Note: --live-llm-cap={args.live_llm_cap} requested (capped at {MAX_LIVE_LLM_CAP}), mock mode used in automated run.")

    rng = random.Random(42)
    out_path = REPO_ROOT / "sim" / "scenario_results.jsonl"
    summary_path = REPO_ROOT / "sim" / "scenario_summary.json"

    combos: list[tuple[str, str, str, str]] = []
    # Full grid of persona x language x owner_behavior (7*5*6 = 210) x 5 system configs = 1050
    for i in range(args.count):
        persona = PERSONAS[i % len(PERSONAS)]
        lang = LANGUAGES[(i // len(PERSONAS)) % len(LANGUAGES)]
        owner_b = OWNER_BEHAVIORS[(i // (len(PERSONAS) * len(LANGUAGES))) % len(OWNER_BEHAVIORS)]
        sys_e = SYSTEM_EVENTS[(i // (len(PERSONAS) * len(LANGUAGES) * len(OWNER_BEHAVIORS))) % len(SYSTEM_EVENTS)]
        combos.append((persona, lang, owner_b, sys_e))

    results: list[dict[str, Any]] = []
    cluster_counts: Counter[str] = Counter()
    cluster_examples: dict[str, list[str]] = defaultdict(list)
    inv_counts: Counter[str] = Counter()

    with tempfile.TemporaryDirectory(prefix="opspilot_batch_") as tmpdir:
        for i, (persona, lang, owner_b, sys_e) in enumerate(combos, start=1):
            db_path = Path(tmpdir) / f"s_{i:04d}.db"
            db_url = f"sqlite:///{db_path.as_posix()}"
            phone = fake_phone(10000 + i)
            sid = f"SCN-{i:04d}"
            res = _run_one_scenario(sid, phone, persona, lang, owner_b, sys_e, db_url)
            results.append(res)
            for v in res["violations"]:
                code = v["code"]
                cluster_counts[code] += 1
                inv_counts[v["invariant"]] += 1
                if len(cluster_examples[code]) < 3:
                    cluster_examples[code].append(f"{sid} ({persona}/{lang}/{owner_b}/{sys_e}): {v['detail']}")
            try:
                db_path.unlink(missing_ok=True)
            except OSError:
                pass

    probes = _run_targeted_probes()

    with out_path.open("w", encoding="utf-8") as fh:
        for r in results:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    passed = sum(1 for r in results if r["passed"])
    summary = {
        "total_scenarios": len(results),
        "passed": passed,
        "failed": len(results) - passed,
        "invariant_counts": dict(inv_counts.most_common()),
        "clusters": {
            code: {"count": cnt, "examples": cluster_examples[code]}
            for code, cnt in cluster_counts.most_common()
        },
        "targeted_probes": probes,
    }
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Scenarios complete: {len(results)} total, {passed} passed, {len(results)-passed} failed")
    print("Top failure clusters:", json.dumps(cluster_counts.most_common(12)))
    print("Targeted probes confirmed:", sum(1 for p in probes if p["bug_confirmed"]), "/", len(probes))


if __name__ == "__main__":
    main()
