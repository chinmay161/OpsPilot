"""FastAPI API routes for OpsPilot Phase 2 orchestration, webhooks, tools, and inspection."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Optional, Union
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import ContactMirror, Conversation
from app.db.session import get_db, normalize_phone
from app.graph.workflow import _to_json_safe, get_workflow_mermaid, run_opspilot_turn
from app.integrations.kipps_client import get_kipps_client
from app.models.schemas import InboundMessageEvent, KippsContact, LeadStage
from app.services.business_actions import BusinessActionsService

router = APIRouter(prefix="/api/v1")


class OpsProcessRequest(InboundMessageEvent):
    """Inbound message payload with optional send_via_kipps toggle."""

    send_via_kipps: Optional[bool] = None


class QuotationRequest(BaseModel):
    phone: str
    sku: str
    quantity: int = Field(gt=0)
    requested_discount_pct: float = Field(default=0.0, ge=0.0, le=100.0)


class AppointmentRequest(BaseModel):
    phone: str
    preferred_slot: str
    purpose: str = "Showroom Visit"


class PaymentLinkRequest(BaseModel):
    phone: str
    amount_inr: Union[int, Decimal]
    reference_id: str


def _first_non_empty(*values: Any) -> Optional[str]:
    for val in values:
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_kipps_webhook_event(payload: dict[str, Any]) -> InboundMessageEvent:
    """Map flexible inbound Kipps webhook JSON keys into an InboundMessageEvent."""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    contact_obj = payload.get("contact") if isinstance(payload.get("contact"), dict) else {}
    sender_obj = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
    msg_obj = payload.get("message") if isinstance(payload.get("message"), dict) else {}

    phone = _first_non_empty(
        payload.get("phone"),
        payload.get("from"),
        payload.get("contact_phone"),
        payload.get("sender_phone"),
        payload.get("wa_id"),
        contact_obj.get("phone"),
        sender_obj.get("phone"),
        data.get("phone"),
        data.get("from"),
        data.get("contact_phone"),
    )
    if not phone:
        raise HTTPException(status_code=422, detail="Missing customer phone in webhook payload")

    text = _first_non_empty(
        payload.get("text"),
        payload.get("message") if isinstance(payload.get("message"), str) else None,
        payload.get("body"),
        payload.get("content"),
        msg_obj.get("text"),
        msg_obj.get("body"),
        msg_obj.get("content"),
        data.get("text"),
        data.get("body"),
        data.get("message") if isinstance(data.get("message"), str) else None,
    )
    if not text:
        raise HTTPException(status_code=422, detail="Missing message text in webhook payload")

    message_id = _first_non_empty(
        payload.get("message_id"),
        payload.get("id"),
        payload.get("msg_id"),
        payload.get("sid"),
        msg_obj.get("id"),
        msg_obj.get("message_id"),
        data.get("message_id"),
        data.get("id"),
    ) or f"kipps_{uuid4().hex[:12]}"

    sender_name = _first_non_empty(
        payload.get("sender_name"),
        payload.get("name"),
        payload.get("profile_name"),
        payload.get("contact_name"),
        contact_obj.get("name"),
        sender_obj.get("name"),
        data.get("sender_name"),
        data.get("name"),
    )

    channel = _first_non_empty(payload.get("channel"), data.get("channel")) or "whatsapp"

    return InboundMessageEvent(
        message_id=message_id,
        phone=phone,
        sender_name=sender_name,
        text=text,
        channel=channel,
    )


@router.post("/ops/process")
def process_ops_message(
    payload: OpsProcessRequest,
    send_via_kipps: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Primary endpoint for Kipps WhatsApp AI Agent API Function & direct testing."""
    effective_send = (
        payload.send_via_kipps if payload.send_via_kipps is not None else send_via_kipps
    )
    event = InboundMessageEvent(
        message_id=payload.message_id,
        phone=payload.phone,
        sender_name=payload.sender_name,
        text=payload.text,
        timestamp=payload.timestamp,
        channel=payload.channel,
    )
    settings = get_settings()
    kipps_client = get_kipps_client(db, settings=settings)
    try:
        return run_opspilot_turn(
            db=db,
            event=event,
            send_via_kipps=effective_send,
            kipps_client=kipps_client,
            settings=settings,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/webhooks/kipps")
def kipps_webhook(
    payload: dict[str, Any] = Body(...),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Inbound Kipps WhatsApp webhook endpoint normalizing flexible payloads."""
    event = _extract_kipps_webhook_event(payload)
    settings = get_settings()
    kipps_client = get_kipps_client(db, settings=settings)
    try:
        return run_opspilot_turn(
            db=db,
            event=event,
            send_via_kipps=True,
            kipps_client=kipps_client,
            settings=settings,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/tools/inventory")
def tool_lookup_inventory(
    q: str = Query(default=""),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Search business catalogue inventory."""
    svc = BusinessActionsService(db)
    items = _to_json_safe(svc.lookup_inventory(q))
    return {"query": q, "items": items, "count": len(items)}


@router.post("/tools/quotation")
def tool_generate_quotation(
    payload: QuotationRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Generate and persist a deterministic INR quotation with 18% GST."""
    svc = BusinessActionsService(db)
    try:
        quote = svc.generate_quotation(
            phone=payload.phone,
            sku=payload.sku,
            quantity=payload.quantity,
            requested_discount_pct=payload.requested_discount_pct,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _to_json_safe(quote)


@router.post("/tools/appointment")
def tool_book_appointment(
    payload: AppointmentRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Book and persist a showroom or consultation appointment."""
    svc = BusinessActionsService(db)
    try:
        apt = svc.book_appointment(
            phone=payload.phone,
            preferred_slot=payload.preferred_slot,
            purpose=payload.purpose,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _to_json_safe(apt)


@router.get("/tools/order-status")
def tool_lookup_order_status(
    phone: str = Query(...),
    order_id: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Look up order status for a customer phone and optional order ID."""
    svc = BusinessActionsService(db)
    try:
        res = svc.lookup_order(phone=phone, order_id=order_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _to_json_safe(res)


@router.post("/tools/payment-link")
def tool_generate_payment_link(
    payload: PaymentLinkRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Generate a deterministic INR payment URL and UPI deep link."""
    svc = BusinessActionsService(db)
    try:
        link = svc.generate_payment_link(
            phone=payload.phone,
            amount_inr=payload.amount_inr,
            reference_id=payload.reference_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _to_json_safe(link)


@router.get("/graph/mermaid")
def graph_mermaid() -> dict[str, str]:
    """Return the compiled LangGraph Mermaid workflow diagram."""
    return {"mermaid": get_workflow_mermaid()}


@router.get("/conversations/{phone}")
def get_conversation_by_phone(
    phone: str,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Inspect persisted contact, transcript, trace, summary, stage, and escalation state."""
    try:
        norm_phone = normalize_phone(phone)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    conv = db.scalar(
        select(Conversation)
        .where(Conversation.phone == norm_phone)
        .order_by(Conversation.updated_at.desc())
    )
    mirror = db.get(ContactMirror, norm_phone)

    if conv is None and mirror is None:
        raise HTTPException(status_code=404, detail=f"Conversation not found for {norm_phone}")

    contact_data: Optional[dict[str, Any]] = None
    if mirror is not None:
        contact_data = KippsContact.model_validate_json(mirror.data_json).model_dump(mode="json")

    messages: list[Any] = []
    trace: list[Any] = []
    summary: Optional[dict[str, Any]] = None
    stage = contact_data.get("stage", LeadStage.NEW_LEAD.value) if contact_data else LeadStage.NEW_LEAD.value
    language = "en"
    escalated = False
    updated_at = mirror.updated_at.isoformat() if mirror is not None else None

    if conv is not None:
        stage = conv.stage
        language = conv.language
        escalated = bool(conv.escalated)
        updated_at = conv.updated_at.isoformat()
        try:
            messages = json.loads(conv.messages_json or "[]")
        except json.JSONDecodeError:
            messages = []
        try:
            trace = json.loads(conv.trace_json or "[]")
        except json.JSONDecodeError:
            trace = []
        if conv.summary_json:
            try:
                summary = json.loads(conv.summary_json)
            except json.JSONDecodeError:
                summary = None

    return {
        "phone": norm_phone,
        "contact": contact_data,
        "stage": stage,
        "language": language,
        "messages": messages,
        "trace": trace,
        "summary": summary,
        "escalated": escalated,
        "updated_at": updated_at,
    }
