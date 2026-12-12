"""Dashboard telemetry aggregation, human escalation resolution, and demo seed/reset services."""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

import httpx
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings, load_business_config
from app.db.models import (
    Appointment,
    ContactMirror,
    Conversation,
    FollowUp,
    KippsOutbox,
    ProcessedMessage,
    Quotation,
    utcnow,
)
from app.db.session import normalize_phone
from app.graph.workflow import _to_json_safe, run_opspilot_turn
from app.integrations.kipps_client import (
    CreditLimitExceededError,
    KippsClient,
    MockKippsClient,
    get_kipps_client,
    get_today_live_call_count,
)
from app.models.schemas import (
    ConversationSummary,
    FollowUpStatus,
    InboundMessageEvent,
    Intent,
    KippsContact,
    LeadStage,
)
from app.services.followup_service import FollowUpService, _as_utc, _serialize_followup
from app.services.llm_client import LLMClient

logger = logging.getLogger(__name__)

_QUALIFIED_AND_BEYOND = frozenset(
    {
        LeadStage.QUALIFIED.value,
        LeadStage.QUOTATION_SENT.value,
        LeadStage.NEGOTIATION.value,
        LeadStage.WON.value,
    }
)


def _safe_json_loads(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _serialize_quotation(row: Quotation) -> dict[str, Any]:
    return {
        "quote_id": row.quote_id,
        "phone": row.phone,
        "items": _safe_json_loads(row.items_json, []),
        "subtotal_inr": float(row.subtotal_inr),
        "discount_pct": float(row.discount_pct),
        "gst_inr": float(row.gst_inr),
        "total_inr": float(row.total_inr),
        "status": row.status,
        "pdf_url": f"/api/v1/quotations/{row.quote_id}/pdf",
        "created_at": _as_utc(row.created_at).isoformat(),
    }


def _serialize_appointment(row: Appointment) -> dict[str, Any]:
    return {
        "appointment_id": row.appointment_id,
        "phone": row.phone,
        "slot": row.slot,
        "purpose": row.purpose,
        "status": row.status,
        "created_at": _as_utc(row.created_at).isoformat(),
    }


def get_dashboard_overview(
    db: Session,
    settings: Optional[Settings] = None,
    kipps_client: Optional[KippsClient] = None,
) -> dict[str, Any]:
    """Aggregate KPIs, pipeline columns, follow-ups, recent activity, and outbox for the dashboard."""
    cfg = settings or get_settings()
    biz_cfg = load_business_config()
    client = kipps_client or get_kipps_client(db, settings=cfg)

    mirrors = list(db.scalars(select(ContactMirror)))
    conversations = list(
        db.scalars(select(Conversation).order_by(Conversation.updated_at.desc()))
    )
    quotations = list(
        db.scalars(select(Quotation).order_by(Quotation.created_at.desc()))
    )
    appointments = list(
        db.scalars(select(Appointment).order_by(Appointment.created_at.desc()))
    )
    followups = list(db.scalars(select(FollowUp)))

    conv_by_phone: dict[str, Conversation] = {}
    for conv in conversations:
        if conv.phone not in conv_by_phone:
            conv_by_phone[conv.phone] = conv

    latest_quote_by_phone: dict[str, Quotation] = {}
    for quote in quotations:
        if quote.phone not in latest_quote_by_phone:
            latest_quote_by_phone[quote.phone] = quote

    pending_count_by_phone: dict[str, int] = {}
    for fu in followups:
        if fu.status == FollowUpStatus.PENDING.value:
            pending_count_by_phone[fu.phone] = pending_count_by_phone.get(fu.phone, 0) + 1

    name_by_phone: dict[str, Optional[str]] = {}
    pipeline: dict[str, list[dict[str, Any]]] = {stage.value: [] for stage in LeadStage}
    leads: list[dict[str, Any]] = []

    qualified_leads = 0
    won_leads = 0
    pipeline_value_inr = 0.0

    for row in mirrors:
        contact = KippsContact.model_validate_json(row.data_json)
        name_by_phone[contact.phone] = contact.name
        conv = conv_by_phone.get(contact.phone)
        summary = _safe_json_loads(conv.summary_json, {}) if conv else {}
        if not isinstance(summary, dict):
            summary = {}

        stage_val = contact.stage.value
        if conv is not None and conv.stage in pipeline:
            stage_val = conv.stage

        updated_dt = _as_utc(
            conv.updated_at if conv is not None and conv.updated_at > row.updated_at else row.updated_at
        )

        card = {
            "phone": contact.phone,
            "name": contact.name or "Unknown Lead",
            "city": contact.city,
            "business": contact.business,
            "stage": stage_val,
            "lead_score": contact.lead_score,
            "priority": contact.priority.value,
            "budget_inr": contact.budget_inr,
            "interested_product": contact.interested_product,
            "tags": list(contact.tags),
            "language": conv.language if conv is not None else "en",
            "escalated": bool(conv.escalated) if conv is not None else False,
            "updated_at": updated_dt.isoformat(),
            "owner_brief": str(summary.get("owner_brief") or ""),
            "pending_followups": pending_count_by_phone.get(contact.phone, 0),
        }
        leads.append(card)
        if stage_val in pipeline:
            pipeline[stage_val].append(card)

        if stage_val in _QUALIFIED_AND_BEYOND:
            qualified_leads += 1
        if stage_val == LeadStage.WON.value:
            won_leads += 1
        if stage_val != LeadStage.LOST.value:
            if contact.budget_inr is not None and contact.budget_inr > 0:
                pipeline_value_inr += float(contact.budget_inr)
            elif contact.phone in latest_quote_by_phone:
                pipeline_value_inr += float(latest_quote_by_phone[contact.phone].total_inr)

    leads.sort(key=lambda c: c["updated_at"], reverse=True)
    for stage_cards in pipeline.values():
        stage_cards.sort(key=lambda c: c["updated_at"], reverse=True)

    total_leads = len(mirrors)
    pending_followups_count = sum(
        1 for fu in followups if fu.status == FollowUpStatus.PENDING.value
    )
    escalations_count = sum(1 for conv in conv_by_phone.values() if conv.escalated)

    ai_resolved_count = 0
    for conv in conv_by_phone.values():
        if conv.escalated:
            continue
        summary_data = _safe_json_loads(conv.summary_json, {})
        actions_list = (
            summary_data.get("actions_taken")
            if isinstance(summary_data, dict)
            else []
        )
        has_action = isinstance(actions_list, list) and len(actions_list) >= 1
        if has_action or conv.stage in _QUALIFIED_AND_BEYOND:
            ai_resolved_count += 1

    conversion_rate_pct = (
        round((won_leads / total_leads) * 100, 1) if total_leads > 0 else 0.0
    )

    live_calls_today = get_today_live_call_count(db)
    daily_cap = cfg.KIPPS_MAX_DAILY_LIVE_CALLS

    # Follow-ups ordered by status (PENDING first) then scheduled_for asc
    sorted_followups = sorted(
        followups,
        key=lambda f: (
            0 if f.status == FollowUpStatus.PENDING.value else 1,
            _as_utc(f.scheduled_for),
            f.step_number,
        ),
    )
    serialized_followups = []
    for fu in sorted_followups:
        item = _serialize_followup(fu)
        item["contact_name"] = name_by_phone.get(fu.phone) or fu.phone
        serialized_followups.append(item)

    # Recent activity feed (latest 25 chronological events, newest first)
    activity: list[dict[str, Any]] = []
    for conv in conversations:
        msgs = _safe_json_loads(conv.messages_json, [])
        if not isinstance(msgs, list):
            continue
        cname = name_by_phone.get(conv.phone) or conv.phone
        for msg in msgs:
            if not isinstance(msg, dict):
                continue
            ts = str(msg.get("timestamp") or _as_utc(conv.updated_at).isoformat())
            role = str(msg.get("role") or "user")
            text = str(msg.get("text") or "")
            activity.append(
                {
                    "type": f"message_{role}",
                    "timestamp": ts,
                    "phone": conv.phone,
                    "title": f"{cname} ({role.title()})",
                    "detail": text[:180],
                    "status": "escalated" if conv.escalated else conv.stage,
                }
            )

    for q in quotations:
        cname = name_by_phone.get(q.phone) or q.phone
        activity.append(
            {
                "type": "quotation",
                "timestamp": _as_utc(q.created_at).isoformat(),
                "phone": q.phone,
                "title": f"Quotation {q.quote_id} for {cname}",
                "detail": f"Total ₹{float(q.total_inr):,.2f} (Discount {float(q.discount_pct)}%)",
                "status": q.status,
            }
        )

    for apt in appointments:
        cname = name_by_phone.get(apt.phone) or apt.phone
        activity.append(
            {
                "type": "appointment",
                "timestamp": _as_utc(apt.created_at).isoformat(),
                "phone": apt.phone,
                "title": f"Appointment {apt.appointment_id} for {cname}",
                "detail": f"{apt.slot} — {apt.purpose}",
                "status": apt.status,
            }
        )

    for fu in followups:
        if fu.status != FollowUpStatus.PENDING.value and fu.executed_at is not None:
            cname = name_by_phone.get(fu.phone) or fu.phone
            activity.append(
                {
                    "type": "followup_executed",
                    "timestamp": _as_utc(fu.executed_at).isoformat(),
                    "phone": fu.phone,
                    "title": f"Follow-up Step {fu.step_number} ({fu.channel}) — {cname}",
                    "detail": f"Status: {fu.status}",
                    "status": fu.status,
                }
            )

    activity.sort(key=lambda item: item["timestamp"], reverse=True)
    recent_activity = activity[:25]

    outbox_rows = list(
        db.scalars(select(KippsOutbox).order_by(KippsOutbox.id.desc()).limit(25))
    )
    outbox: list[dict[str, Any]] = []
    for ob in outbox_rows:
        parsed_payload = _safe_json_loads(ob.payload_json, None)
        if isinstance(parsed_payload, dict):
            outbox.append(parsed_payload)
        else:
            outbox.append(
                {
                    "channel": ob.channel,
                    "phone": ob.phone,
                    "status": ob.mode,
                    "timestamp": _as_utc(ob.created_at).isoformat(),
                }
            )

    return {
        "business": {
            "name": biz_cfg.business_name,
            "industry": biz_cfg.industry,
            "city": biz_cfg.city,
            "currency": biz_cfg.currency,
        },
        "system": {
            "kipps_mode": cfg.KIPPS_MODE,
            "llm_mode": cfg.LLM_MODE,
            "voice_enabled": cfg.KIPPS_VOICE_ENABLED,
            "kipps_live_calls_today": live_calls_today,
            "kipps_daily_cap": daily_cap,
        },
        "kpis": {
            "total_leads": total_leads,
            "qualified_leads": qualified_leads,
            "won_leads": won_leads,
            "pending_followups": pending_followups_count,
            "escalations": escalations_count,
            "ai_resolved": ai_resolved_count,
            "conversion_rate_pct": conversion_rate_pct,
            "pipeline_value_inr": round(pipeline_value_inr, 2),
            "kipps_live_calls_today": live_calls_today,
            "kipps_daily_cap": daily_cap,
        },
        "pipeline": pipeline,
        "leads": leads,
        "followups": serialized_followups,
        "recent_activity": recent_activity,
        "outbox": outbox,
    }


def resolve_escalation(
    db: Session,
    kipps_client: KippsClient,
    phone: str,
    resolution_note: str,
    next_stage: LeadStage = LeadStage.NEGOTIATION,
) -> dict[str, Any]:
    """Resolve an escalated conversation, update CRM safely, and cancel pending follow-ups on WON/LOST."""
    norm_phone = normalize_phone(phone)
    conv = db.scalar(
        select(Conversation)
        .where(Conversation.phone == norm_phone)
        .order_by(Conversation.updated_at.desc())
    )
    mirror = db.get(ContactMirror, norm_phone)

    if conv is None and mirror is None:
        raise LookupError(f"Conversation or contact not found for {norm_phone}")

    note = (resolution_note or "").strip() or "Reviewed by owner"
    now_iso = utcnow().isoformat()

    if conv is not None:
        conv.escalated = False
        conv.stage = next_stage.value

        messages = _safe_json_loads(conv.messages_json, [])
        if not isinstance(messages, list):
            messages = []
        messages.append(
            {
                "role": "system",
                "author": "owner",
                "text": f"[Owner Resolution -> {next_stage.value}] {note}",
                "timestamp": now_iso,
            }
        )
        conv.messages_json = json.dumps(messages, ensure_ascii=False)

        trace = _safe_json_loads(conv.trace_json, [])
        if not isinstance(trace, list):
            trace = []
        trace.append(
            {
                "node": "owner_resolution",
                "status": "ok",
                "duration_ms": 0.0,
                "detail": f"Resolved escalation to {next_stage.value}: {note}",
            }
        )
        conv.trace_json = json.dumps(trace, ensure_ascii=False)

        summary_data = _safe_json_loads(conv.summary_json, None)
        if isinstance(summary_data, dict):
            summary_data["current_stage"] = next_stage.value
            existing_brief = str(summary_data.get("owner_brief") or "").strip()
            summary_data["owner_brief"] = (
                f"{existing_brief} | Owner resolution ({next_stage.value}): {note}".strip(" |")
            )
            summary_data["next_best_action"] = f"Stage updated to {next_stage.value} by owner."
            actions = list(summary_data.get("actions_taken") or [])
            if "owner_resolved" not in actions:
                actions.append("owner_resolved")
            summary_data["actions_taken"] = actions
        else:
            summary_data = ConversationSummary(
                intent=Intent.GENERAL_SUPPORT,
                current_stage=next_stage,
                actions_taken=["owner_resolved"],
                next_best_action=f"Stage updated to {next_stage.value} by owner.",
                owner_brief=f"Owner resolution ({next_stage.value}): {note}",
            ).model_dump(mode="json")
        conv.summary_json = json.dumps(summary_data, ensure_ascii=False)

    db.commit()

    sync_warning: Optional[str] = None
    try:
        updated_contact = kipps_client.update_stage_and_tags(
            norm_phone,
            next_stage,
            ["Owner Reviewed"],
            {"resolution_note": note},
        )
    except (httpx.HTTPError, ValueError, CreditLimitExceededError) as exc:
        logger.warning(
            "Kipps CRM sync warning during resolve_escalation for %s: %s",
            norm_phone,
            exc,
        )
        sync_warning = str(exc)
        updated_contact = kipps_client.get_contact_by_phone(norm_phone)

    cancelled_count = 0
    if next_stage in (LeadStage.WON, LeadStage.LOST):
        cancelled_count = FollowUpService(
            db, kipps_client=kipps_client
        ).cancel_pending_followups(
            norm_phone, reason=f"resolved_{next_stage.value.lower()}"
        )

    lang = (conv.language if conv is not None else "en") or "en"
    if next_stage == LeadStage.WON:
        if lang == "hi":
            customer_msg = f"धन्यवाद! आपका ऑर्डर और भुगतान ({note}) सत्यापित एवं कन्फर्म हो गया है। हमारी टीम शीघ्र ही डिस्पैच विवरण साझा करेगी।"
        elif lang == "mr":
            customer_msg = f"धन्यवाद! तुमची ऑर्डर आणि पेमेंट ({note}) पडताळून कन्फर्म केली आहे. आमची टीम लवकरच डिस्पॅच तपशील शेअर करेल."
        else:
            customer_msg = f"Thank you! Your order/payment ({note}) has been verified and confirmed. Our team will share dispatch details shortly."
    elif next_stage == LeadStage.LOST:
        if lang == "hi":
            customer_msg = f"संपर्क करने के लिए धन्यवाद। हमने आपकी पूछताछ अभी बंद कर दी है ({note})। आवश्यकता होने पर कभी भी संदेश भेजें।"
        elif lang == "mr":
            customer_msg = f"संपर्क साधल्याबद्दल धन्यवाद. आम्ही ही चौकशी सध्या बंद केली आहे ({note}). गरज भासल्यास कधीही मेसेज करा."
        else:
            customer_msg = f"Thank you for reaching out. We have closed this enquiry for now ({note}). Feel free to message anytime."
    else:
        if lang == "hi":
            customer_msg = f"हमारी टीम से अपडेट: {note}। आगे बढ़ने के लिए कृपया बताएं।"
        elif lang == "mr":
            customer_msg = f"आमच्या टीमकडून अपडेट: {note}. पुढे जाण्यासाठी कृपया कळवा."
        else:
            customer_msg = f"Update from our team: {note}. Please let us know if you would like to proceed!"

    customer_notified = False
    try:
        kipps_client.send_whatsapp_message(norm_phone, customer_msg)
        customer_notified = True
    except (httpx.HTTPError, ValueError, CreditLimitExceededError, RuntimeError) as exc:
        logger.warning(
            "Customer notification failed during resolve_escalation for %s: %s",
            norm_phone,
            exc,
        )
        sync_warning = f"{sync_warning}; notify:{exc}".strip("; ") if sync_warning else str(exc)

    if customer_notified and conv is not None:
        msgs = _safe_json_loads(conv.messages_json, [])
        if not isinstance(msgs, list):
            msgs = []
        msgs.append(
            {
                "role": "assistant",
                "author": "owner_resolution",
                "text": customer_msg,
                "timestamp": utcnow().isoformat(),
            }
        )
        conv.messages_json = json.dumps(msgs, ensure_ascii=False)
        db.commit()

    return {
        "phone": norm_phone,
        "stage": next_stage.value,
        "escalated": False,
        "resolution_note": note,
        "cancelled_followups": cancelled_count,
        "customer_notified": customer_notified,
        "sync_warning": sync_warning,
        "contact": updated_contact.model_dump(mode="json") if updated_contact else None,
    }


def reset_demo_data(
    db: Session, kipps_client: Optional[KippsClient] = None
) -> dict[str, Any]:
    """Delete operational demo tables while preserving kipps_usage_log credit audit history."""
    for model in (
        ProcessedMessage,
        ContactMirror,
        Conversation,
        Quotation,
        Appointment,
        FollowUp,
        KippsOutbox,
    ):
        db.execute(delete(model))
    db.commit()

    if isinstance(kipps_client, MockKippsClient):
        kipps_client.outbox.clear()

    return {
        "status": "reset",
        "cleared_tables": [
            "processed_messages",
            "contacts_mirror",
            "conversations",
            "quotations",
            "appointments",
            "follow_ups",
            "kipps_outbox",
        ],
    }


def seed_demo_scenarios(
    db: Session,
    settings: Optional[Settings] = None,
    kipps_client: Optional[KippsClient] = None,
) -> dict[str, Any]:
    """Seed 4 realistic Indian SMB journeys via run_opspilot_turn at 0 live credits and 0 LLM cost."""
    cfg = settings or get_settings()
    reset_demo_data(db, kipps_client=kipps_client)

    seed_settings = cfg.model_copy(update={"KIPPS_MODE": "mock", "LLM_MODE": "mock"})
    mock_kipps = MockKippsClient(db, settings=seed_settings)
    if isinstance(kipps_client, MockKippsClient):
        mock_kipps.outbox = kipps_client.outbox
    mock_llm = LLMClient(settings=seed_settings)

    # Scenario 1: High-Value Bulk Quote (Rajesh Mehta, TechPark Pune) -> QUOTATION_SENT + 4 follow-ups
    run_opspilot_turn(
        db=db,
        event=InboundMessageEvent(
            message_id="seed-rajesh-1",
            phone="+919820112233",
            sender_name="Rajesh Mehta",
            text="Hi, we are setting up our office and looking for ergonomic office chairs.",
        ),
        send_via_kipps=True,
        kipps_client=mock_kipps,
        llm_client=mock_llm,
        settings=seed_settings,
    )
    run_opspilot_turn(
        db=db,
        event=InboundMessageEvent(
            message_id="seed-rajesh-2",
            phone="+919820112233",
            sender_name="Rajesh Mehta",
            text="Need a quotation for 25 ergonomic chairs, budget ₹2,50,000 for Pune.",
        ),
        send_via_kipps=True,
        kipps_client=mock_kipps,
        llm_client=mock_llm,
        settings=seed_settings,
    )
    mock_kipps.upsert_contact(
        KippsContact(
            phone="+919820112233",
            business="TechPark Pune",
            city="Pune",
        ),
        sync_remote=False,
    )

    # Scenario 2: Discount Escalation (Priya Nair, Nova Interiors) -> NEGOTIATION + escalated=True
    run_opspilot_turn(
        db=db,
        event=InboundMessageEvent(
            message_id="seed-priya-1",
            phone="+919819223344",
            sender_name="Priya Nair",
            text="Hi, can you give us an 18% discount on 15 motorized standing desks in Mumbai?",
        ),
        send_via_kipps=True,
        kipps_client=mock_kipps,
        llm_client=mock_llm,
        settings=seed_settings,
    )
    mock_kipps.upsert_contact(
        KippsContact(
            phone="+919819223344",
            business="Nova Interiors",
            city="Mumbai",
        ),
        sync_remote=False,
    )

    # Scenario 3: Hindi Multilingual Lead (Amit Sharma, Sharma Enterprises) -> QUALIFIED + Lang:HI
    run_opspilot_turn(
        db=db,
        event=InboundMessageEvent(
            message_id="seed-amit-1",
            phone="+919833445566",
            sender_name="Amit Sharma",
            text="नमस्ते, मुझे ऑफिस के लिए एर्गोनोमिक कुर्सी का भाव और स्टॉक बताइए",
        ),
        send_via_kipps=True,
        kipps_client=mock_kipps,
        llm_client=mock_llm,
        settings=seed_settings,
    )
    mock_kipps.upsert_contact(
        KippsContact(
            phone="+919833445566",
            business="Sharma Enterprises",
            city="Delhi",
        ),
        sync_remote=False,
    )

    # Scenario 4: Converted / Won Lead (Sneha Kulkarni, Apex Design Co.) -> WON
    run_opspilot_turn(
        db=db,
        event=InboundMessageEvent(
            message_id="seed-sneha-1",
            phone="+919845556677",
            sender_name="Sneha Kulkarni",
            text="Please send a quote for 3 reception lounge sofas, budget ₹1,20,000 in Pune.",
        ),
        send_via_kipps=True,
        kipps_client=mock_kipps,
        llm_client=mock_llm,
        settings=seed_settings,
    )
    run_opspilot_turn(
        db=db,
        event=InboundMessageEvent(
            message_id="seed-sneha-2",
            phone="+919845556677",
            sender_name="Sneha Kulkarni",
            text="Please send me the UPI payment link.",
        ),
        send_via_kipps=True,
        kipps_client=mock_kipps,
        llm_client=mock_llm,
        settings=seed_settings,
    )
    mock_kipps.upsert_contact(
        KippsContact(
            phone="+919845556677",
            business="Apex Design Co.",
            city="Pune",
        ),
        sync_remote=False,
    )
    resolve_escalation(
        db=db,
        kipps_client=mock_kipps,
        phone="+919845556677",
        resolution_note="Payment received via UPI",
        next_stage=LeadStage.WON,
    )

    overview = get_dashboard_overview(
        db, settings=cfg, kipps_client=kipps_client or mock_kipps
    )
    return {
        "status": "seeded",
        "scenarios": 4,
        "overview": _to_json_safe(overview),
    }
