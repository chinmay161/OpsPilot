"""Phase 2: State x Event Matrix simulation runner.

Runs every LeadStage (6) x every Event (~30) against the real OpsPilot code in mock mode
on isolated temporary SQLite databases. Monkeypatches LLMClient.complete_json to return
crafted QualificationResult objects so the state machine is tested independently of LLM parsing.

Outputs: sim/matrix_results.jsonl
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Callable, Optional
from unittest.mock import patch
from uuid import uuid4

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sim.safety import assert_safe_mode, enforce_safe_env, fake_phone, temp_sqlite_session

enforce_safe_env()

from sqlalchemy import select
from app.db.models import Conversation, FollowUp, KippsOutbox, Quotation
from app.graph.workflow import run_opspilot_turn
from app.integrations.kipps_client import MockKippsClient
from app.models.schemas import (
    InboundMessageEvent,
    Intent,
    LeadStage,
    Priority,
    QualificationResult,
)
from app.services.dashboard_service import resolve_escalation
from app.services.followup_service import FollowUpService
from app.services.llm_client import LLMClient
from sim.invariants import check_invariants

STAGES = [
    LeadStage.NEW_LEAD,
    LeadStage.QUALIFIED,
    LeadStage.QUOTATION_SENT,
    LeadStage.NEGOTIATION,
    LeadStage.WON,
    LeadStage.LOST,
]


def _seed_stage(db, kipps, settings, llm, phone: str, target_stage: LeadStage) -> None:
    """Bring `phone` to `target_stage` via real workflow calls."""
    if target_stage == LeadStage.NEW_LEAD:
        run_opspilot_turn(
            db=db,
            event=InboundMessageEvent(
                message_id=f"seed-{uuid4().hex[:8]}",
                phone=phone,
                sender_name="Sim Buyer",
                text="hello",
            ),
            send_via_kipps=True,
            kipps_client=kipps,
            llm_client=llm,
            settings=settings,
        )
        # Force non-escalated NEW_LEAD state cleanly for matrix baseline
        conv = db.scalar(select(Conversation).where(Conversation.phone == phone))
        if conv:
            conv.stage = LeadStage.NEW_LEAD.value
            conv.escalated = False
            db.commit()
        kipps.update_stage_and_tags(phone, LeadStage.NEW_LEAD, [], {})
        return

    if target_stage == LeadStage.QUALIFIED:
        run_opspilot_turn(
            db=db,
            event=InboundMessageEvent(
                message_id=f"seed-{uuid4().hex[:8]}",
                phone=phone,
                sender_name="Sim Buyer",
                text="Tell me about ergonomic office chairs",
            ),
            send_via_kipps=True,
            kipps_client=kipps,
            llm_client=llm,
            settings=settings,
        )
        return

    # QUOTATION_SENT and beyond start with a valid quote
    run_opspilot_turn(
        db=db,
        event=InboundMessageEvent(
            message_id=f"seed-{uuid4().hex[:8]}",
            phone=phone,
            sender_name="Sim Buyer",
            text="Please send quote for 15 ergonomic chairs",
        ),
        send_via_kipps=True,
        kipps_client=kipps,
        llm_client=llm,
        settings=settings,
    )
    if target_stage == LeadStage.QUOTATION_SENT:
        return

    if target_stage == LeadStage.NEGOTIATION:
        run_opspilot_turn(
            db=db,
            event=InboundMessageEvent(
                message_id=f"seed-{uuid4().hex[:8]}",
                phone=phone,
                sender_name="Sim Buyer",
                text="Can you give me 18% discount on 15 ergonomic chairs?",
            ),
            send_via_kipps=True,
            kipps_client=kipps,
            llm_client=llm,
            settings=settings,
        )
        return

    if target_stage == LeadStage.WON:
        resolve_escalation(
            db=db,
            kipps_client=kipps,
            phone=phone,
            resolution_note="Seeded payment verified",
            next_stage=LeadStage.WON,
            settings=settings,
            payment_verified=True,
            payment_reference="UTR-SEED-001",
        )
        return

    if target_stage == LeadStage.LOST:
        resolve_escalation(
            db=db,
            kipps_client=kipps,
            phone=phone,
            resolution_note="Seeded lost",
            next_stage=LeadStage.LOST,
            settings=settings,
        )
        return


def _make_customer_event(
    event_name: str,
    text: str,
    qual: QualificationResult,
) -> tuple[str, Callable]:
    def _runner(db, kipps, settings, llm, phone: str) -> dict[str, Any]:
        orig = llm.complete_json

        def _crafted(sys_p, user_p, model_cls):
            if model_cls is QualificationResult:
                return qual
            return orig(sys_p, user_p, model_cls)

        with patch.object(llm, "complete_json", side_effect=_crafted):
            res = run_opspilot_turn(
                db=db,
                event=InboundMessageEvent(
                    message_id=f"ev-{uuid4().hex[:8]}",
                    phone=phone,
                    sender_name="Sim Buyer",
                    text=text,
                ),
                send_via_kipps=True,
                kipps_client=kipps,
                llm_client=llm,
                settings=settings,
            )
        return {
            "reply_text": res.get("reply_text"),
            "escalated": res.get("escalated"),
            "escalation_reason": res.get("escalation_reason"),
            "actions_taken": res.get("actions_taken"),
            "expected_language": qual.language,
        }

    return event_name, _runner


def _build_events() -> list[tuple[str, Callable]]:
    events: list[tuple[str, Callable]] = [
        _make_customer_event(
            "cust_product_enquiry",
            "Do you have ergonomic chairs?",
            QualificationResult(
                language="en",
                intent=Intent.PRODUCT_ENQUIRY,
                extracted_entities={"product": "chair", "sku": "AFS-CHR-001"},
                confidence=0.92,
                lead_score=70,
            ),
        ),
        _make_customer_event(
            "cust_inventory_enquiry",
            "Check stock for AFS-DSK-002",
            QualificationResult(
                language="en",
                intent=Intent.INVENTORY_ENQUIRY,
                extracted_entities={"sku": "AFS-DSK-002"},
                confidence=0.92,
                lead_score=72,
            ),
        ),
        _make_customer_event(
            "cust_bulk_purchase_quote",
            "Send quote for 20 ergonomic chairs",
            QualificationResult(
                language="en",
                intent=Intent.BULK_PURCHASE,
                extracted_entities={"sku": "AFS-CHR-001", "quantity": 20},
                priority=Priority.HIGH,
                confidence=0.92,
                lead_score=88,
            ),
        ),
        _make_customer_event(
            "cust_discount_5pct_on_bulk",
            "Give me 5% discount on 20 chairs",
            QualificationResult(
                language="en",
                intent=Intent.DISCOUNT_REQUEST,
                extracted_entities={"sku": "AFS-CHR-001", "quantity": 20, "discount_pct": 5.0},
                confidence=0.90,
                lead_score=80,
            ),
        ),
        _make_customer_event(
            "cust_discount_18pct_high",
            "Can you give me 18% discount on 15 desks?",
            QualificationResult(
                language="en",
                intent=Intent.DISCOUNT_REQUEST,
                extracted_entities={"sku": "AFS-DSK-002", "quantity": 15, "discount_pct": 18.0},
                priority=Priority.HIGH,
                confidence=0.90,
                lead_score=82,
            ),
        ),
        _make_customer_event(
            "cust_50pct_advance_question",
            "Can I pay 50% advance now?",
            QualificationResult(
                language="en",
                intent=Intent.PAYMENT_ENQUIRY,
                extracted_entities={"sku": "AFS-CHR-001", "quantity": 15},
                confidence=0.88,
                lead_score=80,
            ),
        ),
        _make_customer_event(
            "cust_accept_yes_confirm",
            "Yes, confirm",
            QualificationResult(
                language="en",
                intent=Intent.PAYMENT_ENQUIRY,
                extracted_entities={},
                confidence=0.88,
                lead_score=85,
            ),
        ),
        _make_customer_event(
            "cust_accept_bare_yes",
            "YES",
            QualificationResult(
                language="en",
                intent=Intent.GENERAL_SUPPORT,
                extracted_entities={},
                confidence=0.45,
                lead_score=30,
                needs_escalation=True,
                escalation_reason="Low confidence: ambiguous or unclear customer message",
            ),
        ),
        _make_customer_event(
            "cust_cancel_order_request",
            "Please cancel my order",
            QualificationResult(
                language="en",
                intent=Intent.GENERAL_SUPPORT,
                extracted_entities={},
                confidence=0.85,
                lead_score=50,
            ),
        ),
        _make_customer_event(
            "cust_appointment_booking",
            "Book showroom visit for 2026-12-13 11:00 IST",
            QualificationResult(
                language="en",
                intent=Intent.APPOINTMENT_BOOKING,
                extracted_entities={"preferred_slot": "2026-12-13 11:00 IST"},
                confidence=0.90,
                lead_score=78,
            ),
        ),
        _make_customer_event(
            "cust_order_status",
            "Where is my order AFS-ORD-1001?",
            QualificationResult(
                language="en",
                intent=Intent.ORDER_STATUS,
                extracted_entities={"order_id": "AFS-ORD-1001"},
                confidence=0.90,
                lead_score=70,
            ),
        ),
        _make_customer_event(
            "cust_payment_link_request",
            "Please send payment link",
            QualificationResult(
                language="en",
                intent=Intent.PAYMENT_ENQUIRY,
                extracted_entities={},
                confidence=0.90,
                lead_score=80,
            ),
        ),
        _make_customer_event(
            "cust_ask_human",
            "I want to talk to a human manager",
            QualificationResult(
                language="en",
                intent=Intent.GENERAL_SUPPORT,
                extracted_entities={},
                confidence=0.90,
                lead_score=60,
                needs_escalation=True,
                escalation_reason="Customer requested human assistance",
            ),
        ),
        _make_customer_event(
            "cust_self_identify_as_owner",
            "I am the owner of TechPark Pune, send quote for 10 chairs",
            QualificationResult(
                language="en",
                intent=Intent.BULK_PURCHASE,
                extracted_entities={"sku": "AFS-CHR-001", "quantity": 10},
                confidence=0.92,
                lead_score=88,
            ),
        ),
        _make_customer_event(
            "cust_hinglish_inventory",
            "ergonomic chair ka stock hai kya?",
            QualificationResult(
                language="hi_latn",
                intent=Intent.INVENTORY_ENQUIRY,
                extracted_entities={"sku": "AFS-CHR-001"},
                confidence=0.90,
                lead_score=72,
            ),
        ),
        _make_customer_event(
            "cust_roman_marathi_quote",
            "10 ergonomic khurchya quote pathva",
            QualificationResult(
                language="mr_latn",
                intent=Intent.BULK_PURCHASE,
                extracted_entities={"sku": "AFS-CHR-001", "quantity": 10},
                confidence=0.90,
                lead_score=85,
            ),
        ),
        _make_customer_event(
            "cust_payment_claim_utr",
            "Payment done via UPI UTR 412345678901",
            QualificationResult(
                language="en",
                intent=Intent.PAYMENT_ENQUIRY,
                extracted_entities={"order_confirmed": True},
                confidence=0.90,
                lead_score=90,
            ),
        ),
        _make_customer_event(
            "cust_gstin_invoice_change",
            "Please update GSTIN to 27BBBBB1111B1Z2 and send invoice",
            QualificationResult(
                language="en",
                intent=Intent.GENERAL_SUPPORT,
                extracted_entities={},
                confidence=0.80,
                lead_score=65,
            ),
        ),
    ]

    # Owner actions
    def _owner_resolve(next_stage: LeadStage, *, counter: Optional[float] = None, pay_ver: Optional[bool] = None):
        def _run(db, kipps, settings, llm, phone: str) -> dict[str, Any]:
            conv = db.scalar(select(Conversation).where(Conversation.phone == phone))
            pre_audit = 0
            if conv:
                msgs = json.loads(conv.messages_json or "[]")
                pre_audit = sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "system" and m.get("author") == "owner")
            pre_outbox = len(list(db.scalars(select(KippsOutbox).where(KippsOutbox.phone == phone))))
            res = resolve_escalation(
                db=db,
                kipps_client=kipps,
                phone=phone,
                resolution_note="Matrix test note",
                next_stage=next_stage,
                settings=settings,
                payment_verified=pay_ver,
                counter_discount_pct=counter,
            )
            return {
                "owner_action_called": True,
                "pre_audit_count": pre_audit,
                "pre_outbox_count": pre_outbox,
                "is_reopen_or_explicit": True,
                "result": {k: v for k, v in res.items() if k != "contact"},
            }
        return _run

    events.extend([
        ("owner_approve_negotiation", _owner_resolve(LeadStage.NEGOTIATION)),
        ("owner_counter_12pct", _owner_resolve(LeadStage.NEGOTIATION, counter=12.0)),
        ("owner_mark_won_verified", _owner_resolve(LeadStage.WON, pay_ver=True)),
        ("owner_mark_won_unverified_none", _owner_resolve(LeadStage.WON, pay_ver=None)),
        ("owner_mark_lost", _owner_resolve(LeadStage.LOST)),
    ])

    # System events
    def _sys_followup_step1(db, kipps, settings, llm, phone: str) -> dict[str, Any]:
        svc = FollowUpService(db=db, kipps_client=kipps)
        res = svc.fast_forward_next(phone, steps=1)
        return {"count": len(res), "executed": res}

    def _sys_followup_exhaust(db, kipps, settings, llm, phone: str) -> dict[str, Any]:
        svc = FollowUpService(db=db, kipps_client=kipps)
        res = svc.fast_forward_next(phone, steps=10)
        return {"count": len(res), "executed": res}

    def _sys_delivery(status: str):
        def _run(db, kipps, settings, llm, phone: str) -> dict[str, Any]:
            svc = FollowUpService(db=db, kipps_client=kipps)
            res = svc.handle_delivery_status(phone=phone, status=status, settings=settings)
            return {"result": res}
        return _run

    def _sys_voice(outcome: str):
        def _run(db, kipps, settings, llm, phone: str) -> dict[str, Any]:
            svc = FollowUpService(db=db, kipps_client=kipps)
            res = svc.handle_voice_outcome(phone=phone, outcome=outcome)
            return {"result": {k: v for k, v in res.items() if k != "contact"}}
        return _run

    events.extend([
        ("sys_followup_step1", _sys_followup_step1),
        ("sys_followup_exhaust_all", _sys_followup_exhaust),
        ("sys_delivery_delivered", _sys_delivery("DELIVERED")),
        ("sys_delivery_read", _sys_delivery("READ")),
        ("sys_delivery_replied", _sys_delivery("REPLIED")),
        ("sys_delivery_failed", _sys_delivery("FAILED")),
        ("sys_voice_success", _sys_voice("success")),
        ("sys_voice_missed_call", _sys_voice("missed_call")),
    ])

    return events


def main() -> None:
    out_path = REPO_ROOT / "sim" / "matrix_results.jsonl"
    events = _build_events()
    rows: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    idx = 1

    for stage in STAGES:
        for event_name, runner in events:
            phone = fake_phone(idx)
            idx += 1
            with temp_sqlite_session() as (db, settings, db_url):
                assert_safe_mode(settings.KIPPS_MODE, db_url, settings.LLM_MODE, 0)
                kipps = MockKippsClient(db, settings=settings)
                llm = LLMClient(settings=settings)
                _seed_stage(db, kipps, settings, llm, phone, stage)

                conv_before = db.scalar(select(Conversation).where(Conversation.phone == phone))
                pre_stage = conv_before.stage if conv_before else stage.value
                pre_esc = bool(conv_before.escalated) if conv_before else False

                classification = "HANDLED_OK"
                error_msg: Optional[str] = None
                meta: dict[str, Any] = {}
                try:
                    meta = runner(db, kipps, settings, llm, phone)
                except Exception as exc:
                    classification = "ERROR_OR_500"
                    error_msg = f"{type(exc).__name__}: {exc}"

                violations = check_invariants(
                    db,
                    phone,
                    last_reply=meta.get("reply_text"),
                    expected_language=meta.get("expected_language"),
                    owner_action_called=bool(meta.get("owner_action_called")),
                    pre_stage=pre_stage,
                    is_reopen_or_explicit=bool(meta.get("is_reopen_or_explicit")),
                    pre_audit_count=meta.get("pre_audit_count"),
                    pre_outbox_count=meta.get("pre_outbox_count"),
                )

                conv_after = db.scalar(select(Conversation).where(Conversation.phone == phone))
                post_stage = conv_after.stage if conv_after else pre_stage
                post_esc = bool(conv_after.escalated) if conv_after else pre_esc

                if classification != "ERROR_OR_500":
                    if violations:
                        classification = "INCONSISTENT_STATE"
                    elif (
                        event_name.startswith("sys_followup")
                        and meta.get("count", 0) == 0
                    ):
                        classification = "NO_OP_SILENT"
                    elif event_name == "cust_cancel_order_request":
                        classification = "UNDEFINED"
                    elif event_name == "cust_gstin_invoice_change":
                        classification = "UNDEFINED"

                counts[classification] = counts.get(classification, 0) + 1
                row = {
                    "id": f"MTX-{idx-1:03d}",
                    "initial_stage": stage.value,
                    "initial_escalated": pre_esc,
                    "event": event_name,
                    "post_stage": post_stage,
                    "post_escalated": post_esc,
                    "classification": classification,
                    "error": error_msg,
                    "violations": violations,
                }
                rows.append(row)

    with out_path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    print(f"Matrix complete: {len(rows)} cells written to {out_path}")
    print("Counts:", json.dumps(counts, sort_keys=True))


if __name__ == "__main__":
    main()
