"""Dashboard telemetry aggregation, human escalation resolution, and demo seed/reset services."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import json
import logging
import statistics
from typing import Any, Optional
from uuid import uuid4

import httpx
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.config import (
    Settings,
    build_quotation_pdf_url,
    get_settings,
    load_business_config,
)
from app.db.models import (
    Appointment,
    ContactMirror,
    Conversation,
    FollowUp,
    KippsOutbox,
    KippsUsageLog,
    ProcessedMessage,
    Quotation,
    utcnow,
)
from app.db.session import normalize_phone
from app.graph.workflow import _to_json_safe, run_opspilot_turn
from app.integrations.kipps_client import (
    CreditLimitExceededError,
    ESCALATION_UPDATE_TEMPLATE_NAME,
    KippsClient,
    LiveKippsClient,
    MockKippsClient,
    get_kipps_client,
    get_today_live_call_count,
    render_escalation_template_text,
    sanitize_template_param,
)
from app.models.schemas import (
    ConversationSummary,
    FollowUpStatus,
    InboundMessageEvent,
    Intent,
    KippsContact,
    LeadStage,
)
from app.services.catalog_service import get_active_business_config, get_catalog_status
from app.services.followup_service import FollowUpService, _as_utc, _serialize_followup
from app.services.llm_client import LLMClient

logger = logging.getLogger(__name__)


class PaymentVerificationRequiredError(ValueError):
    """Raised when attempting to transition a lead to WON without owner payment verification."""


class InvalidCounterOfferError(ValueError):
    """Raised when owner counter_discount_pct is outside the valid 0..50 range."""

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


def _parse_iso_utc(raw: Any) -> Optional[datetime]:
    """Parse an ISO timestamp string safely into a UTC-aware datetime."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        return _as_utc(dt)
    except ValueError:
        return None


_ESTIMATED_INR_PER_LLM_TURN = 0.08
_BASELINE_CREDITS_PER_TURN = 0.35


def _compute_operations_metrics(
    *,
    db: Session,
    mirrors: list[ContactMirror],
    conv_by_phone: dict[str, Conversation],
    quotations: list[Quotation],
    followups: list[FollowUp],
) -> dict[str, Any]:
    """Compute live operations metrics strictly from persisted database records."""
    # 1. Median time-to-quote (first inbound customer message -> first quotation)
    first_quote_at_by_phone: dict[str, datetime] = {}
    for q in quotations:
        q_dt = _as_utc(q.created_at)
        prev = first_quote_at_by_phone.get(q.phone)
        if prev is None or q_dt < prev:
            first_quote_at_by_phone[q.phone] = q_dt

    first_inbound_by_phone: dict[str, datetime] = {}
    user_msg_times_by_phone: dict[str, list[datetime]] = {}
    total_ai_turns = 0

    for phone, conv in conv_by_phone.items():
        msgs = _safe_json_loads(conv.messages_json, [])
        if not isinstance(msgs, list):
            continue
        for msg in msgs:
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            if role == "assistant" and msg.get("author") != "owner_resolution":
                total_ai_turns += 1
            elif role == "user":
                ts = _parse_iso_utc(msg.get("timestamp"))
                if ts is not None:
                    user_msg_times_by_phone.setdefault(phone, []).append(ts)
                    prev_in = first_inbound_by_phone.get(phone)
                    if prev_in is None or ts < prev_in:
                        first_inbound_by_phone[phone] = ts

    ttq_deltas: list[float] = []
    for phone, first_q in first_quote_at_by_phone.items():
        first_in = first_inbound_by_phone.get(phone)
        if first_in is not None:
            delta = max(0.0, (first_q - first_in).total_seconds())
            ttq_deltas.append(delta)

    median_ttq: Optional[float] = (
        round(float(statistics.median(ttq_deltas)), 1) if ttq_deltas else None
    )

    # 2. Quotes sent breakdown
    quotes_issued = sum(1 for q in quotations if q.status == "ISSUED")
    quotes_pending = sum(1 for q in quotations if q.status == "PENDING_APPROVAL")
    quotes_paid = sum(1 for q in quotations if q.status in ("PAID", "ACCEPTED"))
    total_quoted_inr = round(sum(float(q.total_inr) for q in quotations), 2)

    # 3. Follow-up recovery rate
    contact_by_phone: dict[str, KippsContact] = {}
    for m in mirrors:
        try:
            contact_by_phone[m.phone] = KippsContact.model_validate_json(m.data_json)
        except Exception:
            pass

    earliest_exec_fu_by_phone: dict[str, datetime] = {}
    has_fu_by_phone: set[str] = set()
    for fu in followups:
        has_fu_by_phone.add(fu.phone)
        if fu.status in (FollowUpStatus.SENT.value, FollowUpStatus.ESCALATED.value):
            exec_dt = _as_utc(fu.executed_at or fu.created_at)
            prev_exec = earliest_exec_fu_by_phone.get(fu.phone)
            if prev_exec is None or exec_dt < prev_exec:
                earliest_exec_fu_by_phone[fu.phone] = exec_dt

    followed_up_phones: set[str] = set(earliest_exec_fu_by_phone.keys())
    recovered_phones: set[str] = set()

    for phone in has_fu_by_phone:
        contact = contact_by_phone.get(phone)
        conv = conv_by_phone.get(phone)
        cancel_reason = (
            str(contact.custom_fields.get("last_followup_cancel_reason") or "").strip()
            if contact
            else ""
        )
        replied_cancelled = cancel_reason in (
            "customer_replied",
            "delivery_replied_event",
        ) and any(
            fu.phone == phone and fu.status == FollowUpStatus.CANCELLED.value
            for fu in followups
        )
        delivery_replied = any(
            fu.phone == phone and getattr(fu, "delivery_status", None) == "REPLIED"
            for fu in followups
        )
        if replied_cancelled or delivery_replied:
            followed_up_phones.add(phone)

        if phone not in followed_up_phones:
            continue

        stage_val = (
            conv.stage
            if conv is not None
            else (contact.stage.value if contact else LeadStage.NEW_LEAD.value)
        )
        replied_after_exec = False
        exec_cutoff = earliest_exec_fu_by_phone.get(phone)
        if exec_cutoff is not None:
            replied_after_exec = any(
                ts > exec_cutoff for ts in user_msg_times_by_phone.get(phone, [])
            )

        if (
            replied_cancelled
            or delivery_replied
            or replied_after_exec
            or stage_val in (LeadStage.NEGOTIATION.value, LeadStage.WON.value)
        ):
            recovered_phones.add(phone)

    fu_count = len(followed_up_phones)
    rec_count = len(recovered_phones)
    recovery_rate_pct: Optional[float] = (
        round((rec_count / fu_count) * 100.0, 1) if fu_count > 0 else None
    )

    # 4. Cost / turns per conversation (strictly derived from persisted records)
    # Note: KippsUsageLog counts REST/webhook API events, NOT actual Kipps billing credits.
    # Use the observed 0.35 cr/AI-turn baseline for credits and report API calls separately.
    convo_count = len(conv_by_phone)
    avg_turns = round(total_ai_turns / convo_count, 2) if convo_count > 0 else 0.0
    total_live_kipps_calls = sum(
        1 for _ in db.scalars(select(KippsUsageLog.id).where(KippsUsageLog.mode == "live"))
    )
    if convo_count == 0:
        est_credits_per_convo = 0.0
        est_inr_per_convo = 0.0
        live_api_calls_per_convo = 0.0
    else:
        est_credits_per_convo = round(avg_turns * _BASELINE_CREDITS_PER_TURN, 2)
        est_inr_per_convo = round(avg_turns * _ESTIMATED_INR_PER_LLM_TURN, 2)
        live_api_calls_per_convo = round(total_live_kipps_calls / convo_count, 2)

    return {
        "median_time_to_quote_seconds": median_ttq,
        "quotes_sent": {
            "total": len(quotations),
            "issued": quotes_issued,
            "pending_approval": quotes_pending,
            "paid": quotes_paid,
            "total_quoted_inr": total_quoted_inr,
        },
        "followup_recovery": {
            "followed_up_contacts": fu_count,
            "recovered_contacts": rec_count,
            "recovery_rate_pct": recovery_rate_pct,
        },
        "cost_per_conversation": {
            "conversations": convo_count,
            "total_ai_turns": total_ai_turns,
            "avg_turns_per_conversation": avg_turns,
            "estimated_kipps_credits_per_convo": est_credits_per_convo,
            "credits_basis": "estimated_0.35_per_turn",
            "live_api_calls": total_live_kipps_calls,
            "live_api_calls_per_convo": live_api_calls_per_convo,
            "estimated_inr_per_convo": est_inr_per_convo,
            "estimated": True,
        },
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
            "next_best_action": str(summary.get("next_best_action") or ""),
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

    catalog_status = get_catalog_status(settings=cfg)
    metrics = _compute_operations_metrics(
        db=db,
        mirrors=mirrors,
        conv_by_phone=conv_by_phone,
        quotations=quotations,
        followups=followups,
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
        "catalog_status": catalog_status,
        "metrics": metrics,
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


def _format_inr_amount(value: Any) -> str:
    """Format a numeric INR value using Indian comma grouping (e.g. 2,50,000)."""
    dec = Decimal(str(value or 0)).quantize(Decimal("0.01"))
    sign = "-" if dec < 0 else ""
    dec = abs(dec)
    whole_str, frac_str = f"{dec:.2f}".split(".")
    if len(whole_str) > 3:
        tail = whole_str[-3:]
        head = whole_str[:-3]
        groups: list[str] = []
        while len(head) > 2:
            groups.append(head[-2:])
            head = head[:-2]
        if head:
            groups.append(head)
        whole_fmt = ",".join(reversed(groups)) + "," + tail
    else:
        whole_fmt = whole_str
    if frac_str == "00":
        return f"{sign}{whole_fmt}"
    return f"{sign}{whole_fmt}.{frac_str}"


def _q2(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _create_counter_offer_quotation(
    db: Session,
    norm_phone: str,
    counter_discount_pct: float,
    settings: Settings,
) -> Optional[Quotation]:
    """Build a revised ISSUED quotation from the latest quote using active catalog pricing."""
    latest_quote = db.scalar(
        select(Quotation)
        .where(Quotation.phone == norm_phone)
        .order_by(Quotation.created_at.desc())
    )
    if latest_quote is None:
        return None

    active_cfg = get_active_business_config(settings=settings)
    catalogue_by_sku = {item.sku.lower(): item for item in active_cfg.catalogue}

    raw_items = _safe_json_loads(latest_quote.items_json, [])
    if not isinstance(raw_items, list) or not raw_items:
        raw_items = []

    subtotal = Decimal("0.00")
    revised_items: list[dict[str, Any]] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        sku = str(entry.get("sku") or "").strip()
        qty = max(1, int(entry.get("quantity") or 1))
        cat_item = catalogue_by_sku.get(sku.lower())
        if cat_item is not None:
            unit_price = _q2(Decimal(str(cat_item.unit_price_inr)))
            name = cat_item.name
            in_stock = qty <= cat_item.stock_qty
            available_stock = cat_item.stock_qty
            backorder_qty = max(0, qty - cat_item.stock_qty)
            dispatch_days = 2 if in_stock else cat_item.lead_time_days
        else:
            unit_price = _q2(Decimal(str(entry.get("unit_price_inr") or 0)))
            name = str(entry.get("name") or sku or "Item")
            in_stock = bool(entry.get("in_stock", True))
            available_stock = int(entry.get("available_stock", qty))
            backorder_qty = int(entry.get("backorder_qty", 0))
            dispatch_days = int(entry.get("estimated_dispatch_days", 5))
        subtotal += _q2(unit_price * Decimal(qty))
        revised_items.append(
            {
                "sku": sku,
                "name": name,
                "quantity": qty,
                "unit_price_inr": str(unit_price),
                "in_stock": in_stock,
                "available_stock": available_stock,
                "backorder_qty": backorder_qty,
                "estimated_dispatch_days": dispatch_days,
            }
        )

    if not revised_items:
        subtotal = _q2(Decimal(str(latest_quote.subtotal_inr)))

    disc_dec = _q2(Decimal(str(counter_discount_pct)))
    discount_inr = _q2(subtotal * disc_dec / Decimal("100"))
    taxable_inr = _q2(subtotal - discount_inr)
    gst_inr = _q2(taxable_inr * Decimal("0.18"))
    total_inr = _q2(taxable_inr + gst_inr)

    # GAP-14: Supersede all prior PENDING_APPROVAL and ISSUED quotes for this contact
    prior_open_quotes = list(
        db.scalars(
            select(Quotation).where(
                Quotation.phone == norm_phone,
                Quotation.status.in_(("PENDING_APPROVAL", "ISSUED")),
            )
        )
    )
    for pq in prior_open_quotes:
        pq.status = "SUPERSEDED"

    new_quote_id = f"QT-{uuid4().hex[:8].upper()}"
    revised_quote = Quotation(
        quote_id=new_quote_id,
        phone=norm_phone,
        items_json=json.dumps(revised_items, ensure_ascii=False),
        subtotal_inr=subtotal,
        discount_pct=disc_dec,
        gst_inr=gst_inr,
        total_inr=total_inr,
        status="ISSUED",
    )
    db.add(revised_quote)
    db.flush()
    return revised_quote


def resolve_escalation(
    db: Session,
    kipps_client: KippsClient,
    phone: str,
    resolution_note: str,
    next_stage: LeadStage = LeadStage.NEGOTIATION,
    settings: Optional[Settings] = None,
    payment_verified: Optional[bool] = None,
    payment_reference: Optional[str] = None,
    counter_discount_pct: Optional[float] = None,
) -> dict[str, Any]:
    """Resolve an escalated conversation, support counter-offers & payment-verified WON, promote quotes, notify customer, and stay idempotent."""
    cfg = settings or get_settings()
    norm_phone = normalize_phone(phone)

    is_counter_offer = counter_discount_pct is not None
    if is_counter_offer:
        if (
            isinstance(counter_discount_pct, bool)
            or float(counter_discount_pct) < 0.0
            or float(counter_discount_pct) > 50.0
        ):
            raise InvalidCounterOfferError(
                "counter_discount_pct must be between 0 and 50."
            )
        next_stage = LeadStage.NEGOTIATION

    # GAP-04: Strictly require payment_verified is True (reject False, None, or omitted)
    if next_stage == LeadStage.WON and payment_verified is not True:
        raise PaymentVerificationRequiredError(
            "Cannot mark lead as WON without explicit owner payment verification (payment_verified=true)."
        )

    conv = db.scalar(
        select(Conversation)
        .where(Conversation.phone == norm_phone)
        .order_by(Conversation.updated_at.desc())
    )
    mirror = db.get(ContactMirror, norm_phone)

    if conv is None and mirror is None:
        raise LookupError(f"Conversation or contact not found for {norm_phone}")

    note = (resolution_note or "").strip() or (
        f"Counter-offer {float(counter_discount_pct):g}% discount"
        if is_counter_offer and counter_discount_pct is not None
        else "Reviewed by owner"
    )
    clean_ref = (payment_reference or "").strip() or None
    ref_suffix = f" [Ref: {clean_ref}]" if clean_ref else ""

    # Pre-check idempotency for both counter-offers (GAP-09) and standard resolutions
    if not is_counter_offer:
        if next_stage == LeadStage.WON:
            audit_text = f"[Owner Payment Verified -> WON]{ref_suffix} {note}"
        else:
            audit_text = f"[Owner Resolution -> {next_stage.value}] {note}"

        if conv is not None and not conv.escalated and conv.stage == next_stage.value:
            existing_msgs = _safe_json_loads(conv.messages_json, [])
            if isinstance(existing_msgs, list):
                latest_audit = next(
                    (
                        m
                        for m in reversed(existing_msgs)
                        if isinstance(m, dict)
                        and m.get("role") == "system"
                        and m.get("author") == "owner"
                    ),
                    None,
                )
                if latest_audit is not None and latest_audit.get("text") == audit_text:
                    existing_contact = (
                        KippsContact.model_validate_json(mirror.data_json)
                        if mirror is not None
                        else None
                    )
                    return {
                        "phone": norm_phone,
                        "stage": next_stage.value,
                        "escalated": False,
                        "resolution_note": note,
                        "cancelled_followups": 0,
                        "customer_notified": False,
                        "duplicate_ignored": True,
                        "approved_quote_id": None,
                        "counter_discount_pct": None,
                        "payment_verified": next_stage == LeadStage.WON,
                        "payment_reference": clean_ref,
                        "notification_status": "SKIPPED_DUPLICATE",
                        "sync_warning": None,
                        "contact": (
                            existing_contact.model_dump(mode="json")
                            if existing_contact
                            else None
                        ),
                    }
    else:
        audit_text = ""
        target_disc = _q2(Decimal(str(counter_discount_pct)))
        if (
            conv is not None
            and not conv.escalated
            and conv.stage == LeadStage.NEGOTIATION.value
        ):
            latest_issued = db.scalar(
                select(Quotation)
                .where(
                    Quotation.phone == norm_phone,
                    Quotation.status == "ISSUED",
                )
                .order_by(Quotation.created_at.desc())
            )
            existing_msgs = _safe_json_loads(conv.messages_json, [])
            latest_audit = (
                next(
                    (
                        m
                        for m in reversed(existing_msgs)
                        if isinstance(m, dict)
                        and m.get("role") == "system"
                        and m.get("author") == "owner"
                    ),
                    None,
                )
                if isinstance(existing_msgs, list)
                else None
            )
            if (
                latest_issued is not None
                and _q2(Decimal(str(latest_issued.discount_pct))) == target_disc
                and latest_audit is not None
                and str(latest_audit.get("text") or "").startswith(
                    "[Owner Counter-Offer -> NEGOTIATION]"
                )
            ):
                existing_contact = (
                    KippsContact.model_validate_json(mirror.data_json)
                    if mirror is not None
                    else None
                )
                return {
                    "phone": norm_phone,
                    "stage": LeadStage.NEGOTIATION.value,
                    "escalated": False,
                    "resolution_note": note,
                    "cancelled_followups": 0,
                    "customer_notified": False,
                    "duplicate_ignored": True,
                    "approved_quote_id": latest_issued.quote_id,
                    "approved_quote_status": latest_issued.status,
                    "counter_discount_pct": float(latest_issued.discount_pct),
                    "pdf_url": build_quotation_pdf_url(latest_issued.quote_id, cfg),
                    "payment_verified": False,
                    "payment_reference": None,
                    "notification_status": "SKIPPED_DUPLICATE",
                    "sync_warning": None,
                    "contact": (
                        existing_contact.model_dump(mode="json")
                        if existing_contact
                        else None
                    ),
                }

    now_iso = utcnow().isoformat()

    # Promote / revise quotation
    approved_quote: Optional[Quotation] = None
    if is_counter_offer and counter_discount_pct is not None:
        approved_quote = _create_counter_offer_quotation(
            db, norm_phone, float(counter_discount_pct), cfg
        )
        disc_disp = f"{float(counter_discount_pct):g}"
        tot_disp = _format_inr_amount(approved_quote.total_inr) if approved_quote else "N/A"
        audit_text = (
            f"[Owner Counter-Offer -> NEGOTIATION] Offered {disc_disp}% discount "
            f"(Total INR {tot_disp}) — {note}"
        )
    elif next_stage == LeadStage.WON:
        latest_quote = db.scalar(
            select(Quotation)
            .where(
                Quotation.phone == norm_phone,
                Quotation.status.in_(("PENDING_APPROVAL", "ISSUED", "ACCEPTED")),
            )
            .order_by(Quotation.created_at.desc())
        )
        if latest_quote is not None:
            latest_quote.status = "PAID"
            approved_quote = latest_quote
        # GAP-08: Close any remaining orphaned PENDING_APPROVAL quotes
        for pq in db.scalars(
            select(Quotation).where(
                Quotation.phone == norm_phone,
                Quotation.status == "PENDING_APPROVAL",
            )
        ):
            if approved_quote is None or pq.quote_id != approved_quote.quote_id:
                pq.status = "SUPERSEDED"
    elif next_stage == LeadStage.LOST:
        # GAP-08: Reject all open PENDING_APPROVAL quotes when closing lead as LOST
        for pq in db.scalars(
            select(Quotation).where(
                Quotation.phone == norm_phone,
                Quotation.status == "PENDING_APPROVAL",
            )
        ):
            pq.status = "REJECTED"
    elif next_stage == LeadStage.NEGOTIATION:
        pending_quote = db.scalar(
            select(Quotation)
            .where(
                Quotation.phone == norm_phone,
                Quotation.status == "PENDING_APPROVAL",
            )
            .order_by(Quotation.created_at.desc())
        )
        if pending_quote is not None:
            # GAP-08 & GAP-14: Supersede all older PENDING_APPROVAL and prior ISSUED quotes
            for other_q in db.scalars(
                select(Quotation).where(
                    Quotation.phone == norm_phone,
                    Quotation.status.in_(("PENDING_APPROVAL", "ISSUED")),
                    Quotation.quote_id != pending_quote.quote_id,
                )
            ):
                other_q.status = "SUPERSEDED"
            pending_quote.status = "ISSUED"
            approved_quote = pending_quote
    else:
        # GAP-08: On any other owner resolution clearing escalated=False, close orphaned PENDING_APPROVAL quotes
        for pq in db.scalars(
            select(Quotation).where(
                Quotation.phone == norm_phone,
                Quotation.status == "PENDING_APPROVAL",
            )
        ):
            pq.status = "SUPERSEDED"

    if is_counter_offer and counter_discount_pct is not None:
        disc_disp = f"{float(counter_discount_pct):g}"
        tot_disp = _format_inr_amount(approved_quote.total_inr) if approved_quote else "N/A"
        qid_disp = approved_quote.quote_id if approved_quote else "N/A"
        resolved_nba = (
            f"Follow up on counter-offer {qid_disp} ({disc_disp}% discount, Total INR {tot_disp})."
        )
        resolved_brief = (
            f"Owner counter-offer ({disc_disp}% discount, quote {qid_disp}, Total INR {tot_disp}): {note}"
        )
    elif next_stage == LeadStage.WON:
        resolved_nba = (
            f"Payment verified{ref_suffix}; share dispatch confirmation with customer."
        )
        resolved_brief = f"Owner resolution ({next_stage.value}){ref_suffix}: {note}"
    elif next_stage == LeadStage.LOST:
        resolved_nba = "Re-engage in 30 days or archive (marked LOST by owner)."
        resolved_brief = f"Owner resolution ({next_stage.value}){ref_suffix}: {note}"
    else:
        resolved_nba = f"Stage updated to {next_stage.value} by owner."
        resolved_brief = f"Owner resolution ({next_stage.value}){ref_suffix}: {note}"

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
                "text": audit_text,
                "counter_discount_pct": float(counter_discount_pct) if is_counter_offer and counter_discount_pct is not None else None,
                "payment_verified": True if next_stage == LeadStage.WON else None,
                "payment_reference": clean_ref if next_stage == LeadStage.WON else None,
                "timestamp": now_iso,
            }
        )
        conv.messages_json = json.dumps(messages, ensure_ascii=False)

        trace = _safe_json_loads(conv.trace_json, [])
        if not isinstance(trace, list):
            trace = []
        detail_str = (
            f"Counter-offer {float(counter_discount_pct):g}% -> {next_stage.value}: {note}"
            if is_counter_offer and counter_discount_pct is not None
            else f"Resolved escalation to {next_stage.value}: {note}"
        )
        if approved_quote is not None:
            detail_str += f" (quote {approved_quote.quote_id} -> {approved_quote.status})"
        trace.append(
            {
                "node": "owner_counter_offer" if is_counter_offer else "owner_resolution",
                "status": "ok",
                "duration_ms": 0.0,
                "detail": detail_str,
            }
        )
        conv.trace_json = json.dumps(trace, ensure_ascii=False)

        summary_data = _safe_json_loads(conv.summary_json, None)
        if isinstance(summary_data, dict):
            summary_data["current_stage"] = next_stage.value
            existing_brief = str(summary_data.get("owner_brief") or "").strip()
            resolved_brief = (
                f"{existing_brief} | {resolved_brief}".strip(" |")
            )
            summary_data["owner_brief"] = resolved_brief
            summary_data["next_best_action"] = resolved_nba
            actions = list(summary_data.get("actions_taken") or [])
            if "owner_resolved" not in actions:
                actions.append("owner_resolved")
            if is_counter_offer and "counter_offer_sent" not in actions:
                actions.append("counter_offer_sent")
            if next_stage == LeadStage.WON and "payment_verified" not in actions:
                actions.append("payment_verified")
            if approved_quote is not None:
                approved_tag = (
                    f"quote_paid:{approved_quote.quote_id}"
                    if approved_quote.status == "PAID"
                    else f"quote_counter:{approved_quote.quote_id}"
                    if is_counter_offer
                    else f"quote_approved:{approved_quote.quote_id}"
                )
                if approved_tag not in actions:
                    actions.append(approved_tag)
            summary_data["actions_taken"] = actions
        else:
            actions = ["owner_resolved"]
            if is_counter_offer:
                actions.append("counter_offer_sent")
            if next_stage == LeadStage.WON:
                actions.append("payment_verified")
            if approved_quote is not None:
                actions.append(
                    f"quote_paid:{approved_quote.quote_id}"
                    if approved_quote.status == "PAID"
                    else f"quote_counter:{approved_quote.quote_id}"
                    if is_counter_offer
                    else f"quote_approved:{approved_quote.quote_id}"
                )
            summary_data = ConversationSummary(
                intent=Intent.GENERAL_SUPPORT,
                current_stage=next_stage,
                actions_taken=actions,
                next_best_action=resolved_nba,
                owner_brief=resolved_brief,
            ).model_dump(mode="json")
        conv.summary_json = json.dumps(summary_data, ensure_ascii=False)

    # Remove 'Needs Human Review' tag locally before syncing on resolution/counter-offer
    if mirror is not None:
        try:
            existing_c = KippsContact.model_validate_json(mirror.data_json)
            cleaned_tags = [t for t in existing_c.tags if t != "Needs Human Review"]
            mirror.data_json = existing_c.model_copy(
                update={"tags": cleaned_tags}
            ).model_dump_json()
        except Exception:
            pass

    db.commit()

    sync_tags = ["Owner Reviewed"]
    sync_custom_fields: dict[str, Any] = {
        "resolution_note": note,
        "next_best_action": resolved_nba,
        "owner_brief": resolved_brief,
    }
    if is_counter_offer and approved_quote is not None:
        sync_custom_fields["last_quote_id"] = approved_quote.quote_id
        sync_custom_fields["last_quote_total_inr"] = float(approved_quote.total_inr)
        sync_custom_fields["counter_discount_pct"] = float(counter_discount_pct or 0.0)
    if next_stage == LeadStage.WON:
        sync_tags.append("Payment Verified")
        sync_custom_fields["payment_verified"] = True
        if clean_ref:
            sync_custom_fields["payment_reference"] = clean_ref

    sync_warning: Optional[str] = None
    try:
        updated_contact = kipps_client.update_stage_and_tags(
            norm_phone,
            next_stage,
            sync_tags,
            sync_custom_fields,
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
    pdf_url: Optional[str] = None
    if approved_quote is not None:
        pdf_url = build_quotation_pdf_url(approved_quote.quote_id, cfg)
        disc_val = f"{float(approved_quote.discount_pct):g}"
        total_fmt = _format_inr_amount(approved_quote.total_inr)
    else:
        disc_val = ""
        total_fmt = ""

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
    elif approved_quote is not None and pdf_url:
        if lang == "hi":
            customer_msg = (
                f"अच्छी खबर! आपका कोटेशन *{approved_quote.quote_id}* ({disc_val}% डिस्काउंट) स्वीकृत हो गया है।\n"
                f"कुल राशि: ₹{total_fmt} (18% GST सहित)\n"
                f"PDF डाउनलोड: {pdf_url}\n"
                f"नोट: {note}\n\n"
                "क्या आप ऑर्डर कन्फर्म करना चाहेंगे? आगे बढ़ने के लिए *Yes, confirm* लिखकर भेजें।"
            )
        elif lang == "mr":
            customer_msg = (
                f"आनंदाची बातमी! तुमचे कोटेशन *{approved_quote.quote_id}* ({disc_val}% सवलत) मंजूर झाले आहे.\n"
                f"एकूण रक्कम: ₹{total_fmt} (18% GST सह)\n"
                f"PDF डाउनलोड: {pdf_url}\n"
                f"टीप: {note}\n\n"
                "तुम्हाला ऑर्डर कन्फर्म करायची आहे का? पुढे जाण्यासाठी *Yes, confirm* रिप्लाय करा."
            )
        else:
            customer_msg = (
                f"Great news! Your quotation *{approved_quote.quote_id}* ({disc_val}% discount) has been approved.\n"
                f"Grand Total: ₹{total_fmt} (incl. 18% GST)\n"
                f"Download PDF: {pdf_url}\n"
                f"Note: {note}\n\n"
                "Would you like to confirm the order? Reply *Yes, confirm* to proceed."
            )
    else:
        if lang == "hi":
            customer_msg = f"हमारी टीम से अपडेट: {note}। आगे बढ़ने के लिए कृपया बताएं।"
        elif lang == "mr":
            customer_msg = f"आमच्या टीमकडून अपडेट: {note}. पुढे जाण्यासाठी कृपया कळवा."
        else:
            customer_msg = f"Update from our team: {note}. Please let us know if you would like to proceed!"

    customer_name = (
        (updated_contact.name if updated_contact and updated_contact.name else None)
        or "Customer"
    )
    quote_id_param = approved_quote.quote_id if approved_quote is not None else "N/A"
    product_summary = ""
    if approved_quote is not None:
        q_items = _safe_json_loads(approved_quote.items_json, [])
        if isinstance(q_items, list) and q_items and isinstance(q_items[0], dict):
            pname = str(q_items[0].get("name") or q_items[0].get("sku") or "").strip()
            qty = q_items[0].get("quantity")
            product_summary = f"{pname} (x{qty})" if pname and qty else pname
    if not product_summary and updated_contact and updated_contact.interested_product:
        product_summary = str(updated_contact.interested_product)

    is_live_campaign = isinstance(kipps_client, LiveKippsClient) and bool(
        (cfg.KIPPS_HANDOFF_CAMPAIGN_WEBHOOK_URL or "").strip()
    )

    if next_stage == LeadStage.WON:
        raw_status_summary = f"Payment verified ({next_stage.value}){ref_suffix}: {note}. Thank you for your order!"
    elif is_counter_offer and approved_quote is not None and pdf_url:
        raw_status_summary = (
            f"Counter-offer: {disc_val}% discount approved (Total INR {total_fmt}). "
            f"PDF: {pdf_url} — reply YES to accept"
        )
    elif is_counter_offer and approved_quote is not None:
        raw_status_summary = (
            f"Counter-offer: {disc_val}% discount approved (Total INR {total_fmt}) — reply YES to accept"
        )
    elif approved_quote is not None and pdf_url and is_live_campaign:
        raw_status_summary = (
            f"Approved {disc_val}% discount (Total INR {total_fmt}). "
            f"PDF: {pdf_url} — reply YES to confirm."
        )
    elif approved_quote is not None and is_live_campaign:
        raw_status_summary = (
            f"Approved {disc_val}% discount (Total INR {total_fmt}) — reply YES to confirm."
        )
    elif approved_quote is not None:
        raw_status_summary = f"Approved {disc_val}% discount, total INR {total_fmt}"
    else:
        raw_status_summary = f"Stage updated to {next_stage.value}: {note}"

    status_summary = sanitize_template_param(raw_status_summary)
    template_name = ESCALATION_UPDATE_TEMPLATE_NAME
    template_params = [
        sanitize_template_param(customer_name, fallback="Customer"),
        sanitize_template_param(quote_id_param, fallback="N/A"),
        status_summary,
    ]
    transcript_msg = (
        render_escalation_template_text(
            template_params[0], template_params[1], template_params[2]
        )
        if is_live_campaign
        else customer_msg
    )

    customer_notified = False
    notification_status = "SKIPPED"
    try:
        if isinstance(kipps_client, LiveKippsClient):
            notify_res = kipps_client.send_handoff_campaign_update(
                norm_phone,
                transcript_msg,
                template_name=template_name,
                template_params=template_params,
                first_name=template_params[0],
                quote_id=approved_quote.quote_id if approved_quote is not None else "",
                status_summary=status_summary,
                product_summary=product_summary,
                grand_total_inr=total_fmt,
                pdf_url=pdf_url or "",
            )
            if is_live_campaign and notify_res.get("rendered_text"):
                transcript_msg = str(notify_res["rendered_text"])
            notification_status = str(notify_res.get("status") or "SKIPPED").upper()
            customer_notified = notification_status == "SENT"
            if not customer_notified and notify_res.get("reason"):
                reason_str = str(notify_res["reason"])
                sync_warning = (
                    f"{sync_warning}; notify:{reason_str}".strip("; ")
                    if sync_warning
                    else reason_str
                )
        else:
            kipps_client.send_whatsapp_message(
                norm_phone,
                customer_msg,
                template_name=template_name,
                requires_template=True,
            )
            customer_notified = True
            notification_status = "MOCK_SENT"
    except (httpx.HTTPError, ValueError, CreditLimitExceededError, RuntimeError) as exc:
        logger.warning(
            "Customer notification failed during resolve_escalation for %s: %s",
            norm_phone,
            exc,
        )
        notification_status = "FAILED"
        sync_warning = f"{sync_warning}; notify:{exc}".strip("; ") if sync_warning else str(exc)

    if conv is not None:
        msgs = _safe_json_loads(conv.messages_json, [])
        if not isinstance(msgs, list):
            msgs = []
        msgs.append(
            {
                "role": "assistant",
                "author": "owner_resolution",
                "text": transcript_msg,
                "delivery_status": notification_status,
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
        "duplicate_ignored": False,
        "approved_quote_id": approved_quote.quote_id if approved_quote is not None else None,
        "approved_quote_status": approved_quote.status if approved_quote is not None else None,
        "counter_discount_pct": float(counter_discount_pct) if is_counter_offer and counter_discount_pct is not None else None,
        "payment_verified": next_stage == LeadStage.WON,
        "payment_reference": clean_ref,
        "pdf_url": pdf_url,
        "notification_status": notification_status,
        "template_name": template_name,
        "template_params": template_params,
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
        payment_verified=True,
    )

    overview = get_dashboard_overview(
        db, settings=cfg, kipps_client=kipps_client or mock_kipps
    )
    return {
        "status": "seeded",
        "scenarios": 4,
        "overview": _to_json_safe(overview),
    }
