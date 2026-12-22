"""FastAPI API routes for OpsPilot Phase 2 orchestration, webhooks, tools, and inspection."""

from __future__ import annotations

import hmac
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional, Union
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import (
    Settings,
    get_settings,
    load_business_config,
    verify_quotation_token,
)
from app.db.models import Appointment, ContactMirror, Conversation, FollowUp, ProcessedMessage, Quotation
from app.db.session import get_db, normalize_phone
from app.graph.workflow import _to_json_safe, get_workflow_mermaid, run_opspilot_turn
from app.integrations.kipps_client import (
    KippsClient,
    LiveKippsClient,
    get_kipps_client,
    get_today_live_call_count,
    is_unresolved_phone,
)
from app.models.schemas import InboundMessageEvent, KippsContact, LeadStage
from app.services.business_actions import BusinessActionsService
from app.services.catalog_service import load_catalogue
from app.services.dashboard_service import (
    InvalidCounterOfferError,
    PaymentVerificationRequiredError,
    _serialize_appointment,
    _serialize_quotation,
    get_dashboard_overview,
    reset_demo_data,
    resolve_escalation,
    seed_demo_scenarios,
)
from app.services.followup_service import FollowUpService, _serialize_followup
from app.services.pdf_service import generate_quotation_pdf


logger = logging.getLogger(__name__)

_REDACTED_HEADERS = frozenset({"x-opspilot-key", "authorization"})
_ALT_PHONE_BODY_KEYS = (
    "phone_number",
    "user_phone",
    "sender_phone",
    "from",
    "whatsapp_number",
    "contact_phone",
)
_ALT_PHONE_HEADER_KEYS = (
    "x-user-phone",
    "x-phone-number",
)


def _redact_headers(headers: Any) -> dict[str, str]:
    """Return request headers dict with auth secrets redacted."""
    out: dict[str, str] = {}
    for k, v in dict(headers).items():
        lk = str(k).lower()
        out[lk] = "[REDACTED]" if lk in _REDACTED_HEADERS else str(v)
    return out


def _mask_phone_for_log(val: Any) -> str:
    """Mask phone-like strings for safe Render diagnostic logs."""
    if val is None:
        return "<none>"
    raw = str(val).strip()
    if not raw:
        return "<empty>"
    digits = re.sub(r"\D", "", raw)
    if len(digits) >= 4:
        return f"***{digits[-4:]}"
    return raw


_GENERIC_CALLER_NAMES = frozenset({"", "unknown", "customer", "user", "anonymous", "none", "null", "n/a", "na"})


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_contact_id(raw_body: dict[str, Any]) -> Optional[str]:
    """Extract a non-empty contact_id from top-level or nested contact/data objects."""
    candidates: list[Any] = [raw_body.get("contact_id")]
    for nested_key in ("contact", "sender", "user", "data"):
        nested = raw_body.get(nested_key)
        if isinstance(nested, dict):
            candidates.append(nested.get("contact_id"))
            if nested_key == "contact":
                candidates.append(nested.get("id"))
    for val in candidates:
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _resolve_caller_by_contact_id_or_name(
    db: Session,
    raw_body: dict[str, Any],
    sender_name: Optional[str],
) -> Optional[tuple[str, Optional[str], str]]:
    """Instant local ContactMirror lookup by kipps_contact_id or unique case-insensitive name."""
    contact_id = _extract_contact_id(raw_body)
    if contact_id:
        matches = list(
            db.scalars(
                select(ContactMirror).where(
                    ContactMirror.kipps_contact_id == contact_id
                )
            )
        )
        real_matches = [m for m in matches if not is_unresolved_phone(m.phone)]
        if len(real_matches) == 1:
            row = real_matches[0]
            name: Optional[str] = None
            try:
                name = KippsContact.model_validate_json(row.data_json).name
            except Exception:
                name = None
            return row.phone, name, "contact_id"

    name_candidates = (
        raw_body.get("customer_name"),
        raw_body.get("name"),
        sender_name,
    )
    target_name = ""
    for cand in name_candidates:
        if isinstance(cand, str):
            cleaned = cand.strip()
            if cleaned and cleaned.lower() not in _GENERIC_CALLER_NAMES:
                target_name = cleaned.lower()
                break
    if not target_name:
        return None

    matched_rows: dict[str, Optional[str]] = {}
    for row in db.scalars(select(ContactMirror)):
        if is_unresolved_phone(row.phone):
            continue
        try:
            contact = KippsContact.model_validate_json(row.data_json)
        except Exception:
            continue
        cname = (contact.name or "").strip()
        if cname and cname.lower() == target_name:
            matched_rows[row.phone] = cname

    if len(matched_rows) == 1:
        phone, cname = next(iter(matched_rows.items()))
        return phone, cname, "customer_name"
    return None


def _resolve_caller_from_unique_recent_conversation(
    db: Session,
    window_minutes: int = 5,
) -> Optional[tuple[str, Optional[str]]]:
    """Last-resort fallback: return phone if exactly 1 real conversation was active in last N minutes."""
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=window_minutes)
    recent_convs = list(
        db.scalars(
            select(Conversation).order_by(Conversation.updated_at.desc()).limit(25)
        )
    )
    active_phones: set[str] = set()
    for conv in recent_convs:
        if is_unresolved_phone(conv.phone):
            continue
        if conv.updated_at is None:
            continue
        if _as_utc(conv.updated_at) >= cutoff:
            active_phones.add(conv.phone)
    if len(active_phones) != 1:
        return None
    phone = next(iter(active_phones))
    name: Optional[str] = None
    mirror = db.get(ContactMirror, phone)
    if mirror is not None:
        try:
            name = KippsContact.model_validate_json(mirror.data_json).name
        except Exception:
            name = None
    return phone, name


def _resolve_caller_from_local_db(
    db: Session, text: str
) -> Optional[tuple[str, Optional[str]]]:
    """Check local Conversation/ContactMirror for a matching real caller before hitting Kipps REST."""
    target = (text or "").strip().lower()
    if not target:
        return None
    recent_convs = list(
        db.scalars(
            select(Conversation).order_by(Conversation.updated_at.desc()).limit(20)
        )
    )
    for conv in recent_convs:
        if is_unresolved_phone(conv.phone):
            continue
        try:
            msgs = json.loads(conv.messages_json or "[]")
        except json.JSONDecodeError:
            msgs = []
        if not isinstance(msgs, list):
            continue
        matched = False
        for msg in reversed(msgs[-10:]):
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            snippet = str(msg.get("text") or "").strip().lower()
            if snippet and (target == snippet or target in snippet or snippet in target):
                matched = True
                break
        if matched:
            mirror = db.get(ContactMirror, conv.phone)
            name: Optional[str] = None
            if mirror is not None:
                try:
                    name = KippsContact.model_validate_json(mirror.data_json).name
                except Exception:
                    name = None
            return conv.phone, name
    return None


def _extract_alt_caller_phone(
    raw_body: dict[str, Any], headers: Any
) -> Optional[str]:
    """Search common body keys (top-level and nested objects) and headers for a real caller phone."""
    candidates: list[Any] = [raw_body.get(k) for k in _ALT_PHONE_BODY_KEYS]
    for nested_key in ("contact", "sender", "user", "data"):
        nested = raw_body.get(nested_key)
        if isinstance(nested, dict):
            candidates.append(nested.get("phone"))
            for k in _ALT_PHONE_BODY_KEYS:
                candidates.append(nested.get(k))

    header_map = {str(k).lower(): str(v) for k, v in dict(headers).items()}
    for hk in _ALT_PHONE_HEADER_KEYS:
        candidates.append(header_map.get(hk))

    for val in candidates:
        if isinstance(val, str) and not is_unresolved_phone(val):
            return val.strip()
    return None


def _is_valid_api_key(
    x_opspilot_key: Optional[str],
    authorization: Optional[str],
) -> bool:
    expected = get_settings().opspilot_api_key
    if not expected:
        return True

    bearer_token = ""
    if authorization and authorization.lower().startswith("bearer "):
        bearer_token = authorization[7:].strip()

    provided = (x_opspilot_key or "").strip() or bearer_token
    return bool(provided and hmac.compare_digest(provided, expected))


def verify_api_key(
    x_opspilot_key: Optional[str] = Header(default=None, alias="X-OpsPilot-Key"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
) -> None:
    """Enforce optional OPSPILOT_API_KEY via X-OpsPilot-Key or Authorization: Bearer."""
    if not _is_valid_api_key(x_opspilot_key, authorization):
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing OpsPilot API key",
        )


router = APIRouter(prefix="/api/v1", dependencies=[Depends(verify_api_key)])
public_pdf_router = APIRouter(prefix="/api/v1")


class OpsProcessRequest(BaseModel):
    """Inbound message payload accepting full InboundMessageEvent or minimal Kipps API Function payloads."""

    message_id: Optional[str] = None
    phone: Optional[str] = None
    sender_name: Optional[str] = None
    text: str
    timestamp: Optional[datetime] = None
    channel: str = "whatsapp"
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


_OWNER_CMD_RE = re.compile(
    r"^\s*(APPROVE|WON|MARK_WON|VERIFY_PAYMENT|LOST)\s+(\S+)(?:\s+(.*))?$",
    re.IGNORECASE | re.DOTALL,
)
_OWNER_COUNTER_PCT_RE = re.compile(
    r"^\s*COUNTER\s+(-?\d+(?:\.\d+)?)\s*%?(?:\s+(.*))?$",
    re.IGNORECASE | re.DOTALL,
)
_OWNER_COUNTER_PHONE_PCT_RE = re.compile(
    r"^\s*COUNTER\s+(\S+)\s+(-?\d+(?:\.\d+)?)\s*%?(?:\s+(.*))?$",
    re.IGNORECASE | re.DOTALL,
)

_OWNER_CMD_STAGE: dict[str, LeadStage] = {
    "APPROVE": LeadStage.NEGOTIATION,
    "WON": LeadStage.WON,
    "MARK_WON": LeadStage.WON,
    "VERIFY_PAYMENT": LeadStage.WON,
    "LOST": LeadStage.LOST,
}


def _try_handle_owner_command(
    db: Session,
    event: InboundMessageEvent,
    send_via_kipps: bool,
    kipps_client: KippsClient,
    settings: Settings,
) -> Optional[dict[str, Any]]:
    """Intercept APPROVE/WON/LOST/COUNTER commands sent from configured OWNER_PHONE."""
    owner_raw = (settings.OWNER_PHONE or "").strip()
    if not owner_raw:
        return None
    try:
        owner_norm = normalize_phone(owner_raw)
        sender_norm = normalize_phone(event.phone)
    except ValueError:
        return None
    if sender_norm != owner_norm:
        return None

    counter_discount_pct: Optional[float] = None
    # GAP-05: Match COUNTER <phone> <pct> BEFORE COUNTER <pct> so a 10-digit phone is never parsed as %
    counter_phone_match = _OWNER_COUNTER_PHONE_PCT_RE.match(event.text or "")
    counter_match = _OWNER_COUNTER_PCT_RE.match(event.text or "")

    if counter_phone_match:
        cmd = "COUNTER"
        target_raw = counter_phone_match.group(1).strip()
        counter_discount_pct = float(counter_phone_match.group(2))
        note = (counter_phone_match.group(3) or "").strip() or (
            f"Owner WhatsApp counter-offer: {counter_discount_pct:g}%"
        )
        target_stage = LeadStage.NEGOTIATION
    elif counter_match:
        cmd = "COUNTER"
        counter_discount_pct = float(counter_match.group(1))
        note = (counter_match.group(2) or "").strip() or (
            f"Owner WhatsApp counter-offer: {counter_discount_pct:g}%"
        )
        target_stage = LeadStage.NEGOTIATION
        latest_esc = db.scalar(
            select(Conversation)
            .where(Conversation.escalated.is_(True))
            .order_by(Conversation.updated_at.desc())
        ) or db.scalar(
            select(Conversation).order_by(Conversation.updated_at.desc())
        )
        if latest_esc is None:
            return {
                "owner_command": True,
                "command": cmd,
                "duplicate_ignored": False,
                "reply_text": "No active conversation found for COUNTER command.",
                "error": "no_active_conversation",
            }
        target_raw = latest_esc.phone
    else:
        match = _OWNER_CMD_RE.match(event.text or "")
        if not match:
            return None
        cmd = match.group(1).upper()
        target_raw = match.group(2).strip()
        note = (match.group(3) or "").strip() or f"Owner WhatsApp command: {cmd}"
        target_stage = _OWNER_CMD_STAGE[cmd]

    if db.get(ProcessedMessage, event.message_id) is not None:
        return {
            "owner_command": True,
            "command": cmd,
            "duplicate_ignored": True,
            "reply_text": "",
        }

    try:
        is_won_cmd = target_stage == LeadStage.WON
        payment_ref = None
        if cmd in ("VERIFY_PAYMENT", "MARK_WON"):
            m_std = _OWNER_CMD_RE.match(event.text or "")
            if m_std:
                payment_ref = (m_std.group(3) or "").strip() or None
        res = resolve_escalation(
            db=db,
            kipps_client=kipps_client,
            phone=target_raw,
            resolution_note=note,
            next_stage=target_stage,
            settings=settings,
            payment_verified=True if is_won_cmd else None,
            payment_reference=payment_ref,
            counter_discount_pct=counter_discount_pct,
        )
    except (ValueError, LookupError) as exc:
        err_reply = f"Owner command failed for {target_raw}: {exc}"
        if send_via_kipps:
            kipps_client.send_whatsapp_message(owner_norm, err_reply)
        return {
            "owner_command": True,
            "command": cmd,
            "target_phone": target_raw,
            "duplicate_ignored": False,
            "reply_text": err_reply,
            "error": str(exc),
        }

    db.add(ProcessedMessage(message_id=str(event.message_id), phone=owner_norm))
    db.commit()

    owner_reply = (
        f"Updated {res['phone']} -> {res['stage']} "
        f"(customer_notified={res['customer_notified']})."
    )
    if send_via_kipps:
        kipps_client.send_whatsapp_message(owner_norm, owner_reply)

    return _to_json_safe(
        {
            "owner_command": True,
            "command": cmd,
            "target_phone": res["phone"],
            "stage": res["stage"],
            "customer_notified": res["customer_notified"],
            "reply_text": owner_reply,
            "resolution": res,
            "duplicate_ignored": False,
        }
    )


@router.post("/ops/process")
def process_ops_message(
    request: Request,
    raw_body: dict[str, Any] = Body(...),
    send_via_kipps: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Primary endpoint for Kipps WhatsApp AI Agent API Function & direct testing."""
    redacted_headers = _redact_headers(request.headers)
    logger.info(
        "POST /api/v1/ops/process headers=%s body=%s",
        json.dumps(redacted_headers, ensure_ascii=False),
        json.dumps(raw_body, ensure_ascii=False, default=str),
    )

    try:
        payload = OpsProcessRequest.model_validate(raw_body)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    effective_send = (
        payload.send_via_kipps if payload.send_via_kipps is not None else send_via_kipps
    )
    settings = get_settings()
    kipps_client = get_kipps_client(db, settings=settings)

    raw_phone = (payload.phone or "").strip()
    resolved_phone = raw_phone
    resolved_name = (payload.sender_name or "").strip() or None

    if is_unresolved_phone(resolved_phone):
        non_empty_keys = [
            k
            for k, v in raw_body.items()
            if k not in ("message", "text", "body", "content")
            and v is not None
            and (not isinstance(v, str) or v.strip() != "")
        ]
        logger.warning(
            "Missing/placeholder phone on /ops/process: keys=%s customer_name=%r name=%r "
            "session_id=%r conversation_id=%r contact_id=%r phone=%s from=%s",
            non_empty_keys,
            raw_body.get("customer_name"),
            raw_body.get("name"),
            raw_body.get("session_id"),
            raw_body.get("conversation_id"),
            _extract_contact_id(raw_body) or "<none>",
            _mask_phone_for_log(raw_body.get("phone")),
            _mask_phone_for_log(raw_body.get("from")),
        )

        alt_phone = _extract_alt_caller_phone(raw_body, request.headers)
        if alt_phone:
            logger.info("Resolved caller phone from request body/headers: %s", _mask_phone_for_log(alt_phone))
            resolved_phone = alt_phone
        else:
            # 1. Instant local DB match (<10 ms) by contact_id or unique customer_name
            cm_match = _resolve_caller_by_contact_id_or_name(db, raw_body, resolved_name)
            if cm_match is not None:
                fb_phone, fb_name, matched_by = cm_match
                logger.info(
                    "Resolved caller phone from local ContactMirror via %s (phone=%s, name=%s)",
                    matched_by,
                    _mask_phone_for_log(fb_phone),
                    fb_name or "",
                )
                resolved_phone = fb_phone
                if fb_name and (
                    not resolved_name
                    or resolved_name.lower() in _GENERIC_CALLER_NAMES
                ):
                    resolved_name = fb_name
            elif settings.KIPPS_MODE == "live" and isinstance(kipps_client, LiveKippsClient):
                # 2. Local recent message text match
                local_match = _resolve_caller_from_local_db(db, payload.text)
                if local_match is not None:
                    fb_phone, fb_name = local_match
                    logger.info(
                        "Resolved caller phone from local DB (phone=%s, name=%s)",
                        _mask_phone_for_log(fb_phone),
                        fb_name or "",
                    )
                    resolved_phone = fb_phone
                    if fb_name and (
                        not resolved_name
                        or resolved_name.lower() in _GENERIC_CALLER_NAMES
                    ):
                        resolved_name = fb_name
                else:
                    # 3. Kipps REST fallback (capped at 4.0s per call, no double-timeout chaining)
                    logger.warning(
                        "Triggering Kipps caller fallback (phone=%s, from=%s, contact_id=%s)",
                        _mask_phone_for_log(raw_body.get("phone")),
                        _mask_phone_for_log(raw_body.get("from")),
                        _extract_contact_id(raw_body) or "<none>",
                    )
                    fallback = kipps_client.resolve_recent_whatsapp_caller(text=payload.text)
                    if fallback is not None:
                        fb_phone, fb_name = fallback
                        logger.info(
                            "Resolved caller phone from Kipps API: %s (name=%s)",
                            _mask_phone_for_log(fb_phone),
                            fb_name,
                        )
                        resolved_phone = fb_phone
                        if fb_name and (
                            not resolved_name
                            or resolved_name.lower() in _GENERIC_CALLER_NAMES
                        ):
                            resolved_name = fb_name
                    else:
                        # 4. Last-resort live recency fallback: unique active conversation in last 5 min
                        recent_match = _resolve_caller_from_unique_recent_conversation(
                            db, window_minutes=5
                        )
                        if recent_match is not None:
                            fb_phone, fb_name = recent_match
                            logger.warning(
                                "Resolved empty Kipps phone via unique 5-min active conversation fallback"
                            )
                            resolved_phone = fb_phone
                            if fb_name and (
                                not resolved_name
                                or resolved_name.lower() in _GENERIC_CALLER_NAMES
                            ):
                                resolved_name = fb_name

    if is_unresolved_phone(resolved_phone):
        # Preserve valid placeholder phone in mock/offline calls so existing smoke tests pass;
        # reject blank / "unknown" / unparseable phone values with 422.
        try:
            normalize_phone(raw_phone)
            resolved_phone = raw_phone
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail="Unable to resolve caller phone number",
            ) from exc

    event = InboundMessageEvent(
        message_id=(payload.message_id or "").strip() or f"ops_{uuid4().hex[:12]}",
        phone=resolved_phone,
        sender_name=resolved_name,
        text=payload.text,
        timestamp=payload.timestamp or datetime.now(timezone.utc),
        channel=payload.channel,
    )
    owner_res = _try_handle_owner_command(
        db=db,
        event=event,
        send_via_kipps=effective_send,
        kipps_client=kipps_client,
        settings=settings,
    )
    if owner_res is not None:
        return owner_res
    try:
        return run_opspilot_turn(
            db=db,
            event=event,
            send_via_kipps=effective_send,
            kipps_client=kipps_client,
            settings=settings,
            defer_kipps_sync=(settings.KIPPS_MODE == "live"),
            kipps_client_factory=get_kipps_client,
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
    owner_res = _try_handle_owner_command(
        db=db,
        event=event,
        send_via_kipps=True,
        kipps_client=kipps_client,
        settings=settings,
    )
    if owner_res is not None:
        return owner_res
    try:
        return run_opspilot_turn(
            db=db,
            event=event,
            send_via_kipps=True,
            kipps_client=kipps_client,
            settings=settings,
            defer_kipps_sync=(settings.KIPPS_MODE == "live"),
            kipps_client_factory=get_kipps_client,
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
    # GAP-08: Ensure /tools/quotation also escalates the conversation when discount exceeds cap
    if quote.get("requires_approval"):
        norm_phone = normalize_phone(payload.phone)
        conv = db.scalar(
            select(Conversation)
            .where(Conversation.phone == norm_phone)
            .order_by(Conversation.updated_at.desc())
        )
        reason_text = (
            f"Quotation {quote['quote_id']} requested {quote['discount_pct']}% discount "
            "exceeding auto-approval limit."
        )
        if conv is None:
            conv = Conversation(
                id=f"conv_{uuid4().hex[:12]}",
                phone=norm_phone,
                stage=LeadStage.NEGOTIATION.value,
                language="en",
                messages_json="[]",
                trace_json="[]",
                summary_json=json.dumps(
                    {
                        "intent": "DISCOUNT_REQUEST",
                        "current_stage": LeadStage.NEGOTIATION.value,
                        "actions_taken": [f"quotation_generated:{quote['quote_id']}"],
                        "next_best_action": f"Review pending approval quotation {quote['quote_id']}.",
                        "owner_brief": reason_text,
                    }
                ),
                escalated=True,
            )
            db.add(conv)
        else:
            conv.escalated = True
            if conv.stage not in (LeadStage.WON.value, LeadStage.LOST.value):
                conv.stage = LeadStage.NEGOTIATION.value
        mirror = db.get(ContactMirror, norm_phone)
        if mirror is not None:
            try:
                contact = KippsContact.model_validate_json(mirror.data_json)
                if "Needs Human Review" not in contact.tags:
                    mirror.data_json = contact.model_copy(
                        update={"tags": [*contact.tags, "Needs Human Review"]}
                    ).model_dump_json()
            except Exception:
                pass
        db.commit()
    return _to_json_safe(quote)


@public_pdf_router.get("/quotations/{quote_id}/pdf")
def download_quotation_pdf(
    quote_id: str,
    token: Optional[str] = Query(default=None),
    x_opspilot_key: Optional[str] = Header(default=None, alias="X-OpsPilot-Key"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    db: Session = Depends(get_db),
) -> Response:
    """Generate and return a B2B GST PDF quotation (authorized by signed ?token= or API key)."""
    expected_key = get_settings().opspilot_api_key
    if expected_key:
        token_ok = verify_quotation_token(quote_id, token, expected_key)
        header_ok = _is_valid_api_key(x_opspilot_key, authorization)
        if not token_ok and not header_ok:
            raise HTTPException(
                status_code=401,
                detail="Invalid or missing OpsPilot API key or PDF token",
            )

    quotation = db.get(Quotation, quote_id)
    if quotation is None:
        raise HTTPException(status_code=404, detail=f"Quotation {quote_id} not found")

    mirror = db.get(ContactMirror, quotation.phone)
    contact = (
        KippsContact.model_validate_json(mirror.data_json)
        if mirror is not None
        else None
    )
    pdf_bytes = generate_quotation_pdf(
        quotation_row=quotation,
        contact=contact,
        business_config=load_business_config(),
    )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{quote_id}.pdf"'},
    )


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

    quotations_rows = list(
        db.scalars(
            select(Quotation)
            .where(Quotation.phone == norm_phone)
            .order_by(Quotation.created_at.desc())
        )
    )
    appointments_rows = list(
        db.scalars(
            select(Appointment)
            .where(Appointment.phone == norm_phone)
            .order_by(Appointment.created_at.desc())
        )
    )
    followups_rows = list(
        db.scalars(
            select(FollowUp)
            .where(FollowUp.phone == norm_phone)
            .order_by(FollowUp.step_number.asc(), FollowUp.scheduled_for.asc())
        )
    )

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
        "quotations": [_serialize_quotation(q) for q in quotations_rows],
        "appointments": [_serialize_appointment(a) for a in appointments_rows],
        "followups": [_serialize_followup(f) for f in followups_rows],
    }


class ResolveEscalationRequest(BaseModel):
    resolution_note: str = Field(default="Reviewed by owner")
    next_stage: LeadStage = LeadStage.NEGOTIATION
    target_stage: Optional[str] = None
    action: Optional[str] = None
    counter_discount_pct: Optional[float] = None
    payment_verified: Optional[bool] = None
    payment_reference: Optional[str] = None


@router.post("/catalog/sync")
def sync_catalog() -> dict[str, Any]:
    """Force-refresh catalogue from CATALOG_SHEET_CSV_URL (bypassing TTL) or reload local JSON."""
    items, status = load_catalogue(settings=get_settings(), force_refresh=True)
    return {
        **status,
        "skus": [item.sku for item in items],
    }


@router.get("/dashboard/overview")
def dashboard_overview(
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Return full dashboard telemetry, KPIs, pipeline board, follow-ups, activity, and outbox."""
    settings = get_settings()
    kipps_client = get_kipps_client(db, settings=settings)
    return _to_json_safe(
        get_dashboard_overview(db=db, settings=settings, kipps_client=kipps_client)
    )


@router.post("/conversations/{phone}/resolve")
def resolve_conversation_escalation(
    phone: str,
    payload: ResolveEscalationRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Resolve an escalated lead, issue an owner counter-offer, or advance CRM stage."""
    settings = get_settings()
    kipps_client = get_kipps_client(db, settings=settings)

    effective_stage = payload.next_stage
    raw_target = (payload.target_stage or payload.action or "").strip().upper()
    if raw_target == "COUNTER_OFFER":
        effective_stage = LeadStage.NEGOTIATION
    elif raw_target:
        try:
            effective_stage = LeadStage(raw_target)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=f"Invalid target_stage/action: {raw_target}"
            ) from exc

    try:
        return _to_json_safe(
            resolve_escalation(
                db=db,
                kipps_client=kipps_client,
                phone=phone,
                resolution_note=payload.resolution_note,
                next_stage=effective_stage,
                settings=settings,
                payment_verified=payload.payment_verified,
                payment_reference=payload.payment_reference,
                counter_discount_pct=payload.counter_discount_pct,
            )
        )
    except (PaymentVerificationRequiredError, InvalidCounterOfferError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/demo/seed")
def demo_seed(
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Seed 4 realistic Indian SMB customer journeys at 0 live credits."""
    settings = get_settings()
    kipps_client = get_kipps_client(db, settings=settings)
    return seed_demo_scenarios(db=db, settings=settings, kipps_client=kipps_client)


@router.post("/demo/reset")
def demo_reset(
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Clear operational demo tables while preserving kipps_usage_log."""
    settings = get_settings()
    kipps_client = get_kipps_client(db, settings=settings)
    return reset_demo_data(db=db, kipps_client=kipps_client)


class FastForwardRequest(BaseModel):
    steps: int = Field(default=1, ge=1, le=10)


class RunDueFollowupsRequest(BaseModel):
    now: Optional[datetime] = None


class SyncDeliveryStatusRequest(BaseModel):
    campaign_uuids: Optional[list[str]] = None


@router.get("/followups")
def list_followups(
    phone: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Return scheduled follow-up queue ordered by scheduled_for."""
    stmt = select(FollowUp)
    if phone:
        try:
            norm_phone = normalize_phone(phone)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        stmt = stmt.where(FollowUp.phone == norm_phone)
    if status:
        stmt = stmt.where(FollowUp.status == status.strip().upper())

    rows = list(
        db.scalars(stmt.order_by(FollowUp.scheduled_for.asc(), FollowUp.step_number.asc()))
    )
    items = [_serialize_followup(row) for row in rows]
    return {"followups": items, "count": len(items)}


@router.post("/followups/run-due")
def run_due_followups(
    payload: Optional[RunDueFollowupsRequest] = Body(default=None),
    now: Optional[datetime] = Query(default=None),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Execute all PENDING follow-ups whose scheduled_for <= now."""
    effective_now = payload.now if (payload is not None and payload.now is not None) else now
    settings = get_settings()
    kipps_client = get_kipps_client(db, settings=settings)
    svc = FollowUpService(db=db, kipps_client=kipps_client)
    receipts = svc.run_due_followups(now=effective_now)
    return {"executed": _to_json_safe(receipts), "count": len(receipts)}


@router.post("/followups/sync-delivery-status")
def sync_delivery_statuses(
    payload: Optional[SyncDeliveryStatusRequest] = Body(default=None),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Poll Kipps `GET /campaign/whatsapp-status/{campaign_uuid}/` and replay receipts."""
    settings = get_settings()
    kipps_client = get_kipps_client(db, settings=settings)
    svc = FollowUpService(db=db, kipps_client=kipps_client)
    explicit = payload.campaign_uuids if payload is not None else None
    result = svc.sync_kipps_delivery_statuses(
        kipps_client=kipps_client,
        settings=settings,
        campaign_uuids=explicit,
    )
    return _to_json_safe(result)


@router.post("/demo/fast-forward/{phone}")
def demo_fast_forward(
    phone: str,
    steps: Optional[int] = Query(default=None, ge=1, le=10),
    payload: Optional[FastForwardRequest] = Body(default=None),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Demo clock accelerator: execute the next pending follow-up step(s) for a phone."""
    try:
        norm_phone = normalize_phone(phone)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    effective_steps = steps if steps is not None else (payload.steps if payload is not None else 1)
    settings = get_settings()
    kipps_client = get_kipps_client(db, settings=settings)
    svc = FollowUpService(db=db, kipps_client=kipps_client)

    receipts = svc.fast_forward_next(norm_phone, steps=effective_steps)
    updated_contact = kipps_client.get_contact_by_phone(norm_phone)
    conv = db.scalar(
        select(Conversation)
        .where(Conversation.phone == norm_phone)
        .order_by(Conversation.updated_at.desc())
    )
    return {
        "phone": norm_phone,
        "executed": _to_json_safe(receipts),
        "count": len(receipts),
        "contact": updated_contact.model_dump(mode="json") if updated_contact else None,
        "escalated": bool(conv.escalated) if conv is not None else False,
    }


def _extract_transcript_text(raw: Any) -> Optional[str]:
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if isinstance(raw, list):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, dict):
                role = item.get("role") or item.get("speaker") or ""
                text = item.get("text") or item.get("content") or item.get("message") or ""
                if text:
                    parts.append(f"{role}: {text}".strip(": "))
            elif isinstance(item, str) and item.strip():
                parts.append(item.strip())
        joined = "\n".join(parts).strip()
        return joined or None
    if isinstance(raw, dict):
        dumped = json.dumps(raw, ensure_ascii=False).strip()
        return dumped or None
    return None


@public_pdf_router.post("/webhooks/delivery-status")
def kipps_delivery_status_webhook(
    payload: dict[str, Any] = Body(...),
    token: Optional[str] = Query(default=None),
    api_key: Optional[str] = Query(default=None),
    x_opspilot_key: Optional[str] = Header(default=None, alias="X-OpsPilot-Key"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Receive WhatsApp delivery/read/replied/failed status events (supports header or ?token=/?api_key=)."""
    expected_key = get_settings().opspilot_api_key
    if expected_key:
        header_ok = _is_valid_api_key(x_opspilot_key, authorization)
        query_candidate = (token or api_key or "").strip()
        query_ok = bool(
            query_candidate and hmac.compare_digest(query_candidate, expected_key)
        )
        if not header_ok and not query_ok:
            raise HTTPException(
                status_code=401,
                detail="Invalid or missing OpsPilot API key or webhook token",
            )

    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    contact_obj = payload.get("contact") if isinstance(payload.get("contact"), dict) else {}
    ws_obj = (
        payload.get("whatsapp_message_status")
        if isinstance(payload.get("whatsapp_message_status"), dict)
        else (
            data.get("whatsapp_message_status")
            if isinstance(data.get("whatsapp_message_status"), dict)
            else {}
        )
    )

    phone = _first_non_empty(
        payload.get("phone"),
        payload.get("phone_number"),
        payload.get("to"),
        payload.get("recipient"),
        payload.get("contact_phone"),
        contact_obj.get("phone"),
        contact_obj.get("phone_number"),
        data.get("phone"),
        data.get("phone_number"),
        data.get("to"),
        data.get("recipient"),
    )
    if not phone:
        raise HTTPException(
            status_code=422, detail="Missing customer phone in delivery-status payload"
        )

    status = _first_non_empty(
        payload.get("delivery_status"),
        payload.get("status"),
        payload.get("event"),
        payload.get("event_type"),
        ws_obj.get("delivery_status"),
        data.get("delivery_status"),
        data.get("status"),
        data.get("event"),
    )
    if not status:
        raise HTTPException(
            status_code=422, detail="Missing status/event in delivery-status payload"
        )

    quote_id = _first_non_empty(payload.get("quote_id"), data.get("quote_id"))
    campaign_id = _first_non_empty(
        payload.get("campaign_id"),
        payload.get("campaign_uuid"),
        data.get("campaign_id"),
        data.get("campaign_uuid"),
    )
    message_id = _first_non_empty(
        payload.get("message_id"),
        payload.get("id"),
        data.get("message_id"),
        data.get("id"),
    )
    error_message = _first_non_empty(
        payload.get("error_message"),
        payload.get("reason"),
        ws_obj.get("error_message"),
        data.get("error_message"),
        data.get("reason"),
    )
    raw_ts = _first_non_empty(
        payload.get("timestamp"),
        ws_obj.get("created_at"),
        data.get("timestamp"),
        data.get("created_at"),
    )
    event_ts: Optional[datetime] = None
    if raw_ts:
        try:
            event_ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        except ValueError:
            event_ts = None

    settings = get_settings()
    kipps_client = get_kipps_client(db, settings=settings)
    svc = FollowUpService(db=db, kipps_client=kipps_client)
    try:
        result = svc.handle_delivery_status(
            phone=phone,
            status=status,
            quote_id=quote_id,
            campaign_id=campaign_id,
            message_id=message_id,
            timestamp=event_ts,
            error_message=error_message,
            settings=settings,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _to_json_safe(result)


@router.post("/webhooks/kipps/voice-outcome")
def kipps_voice_outcome_webhook(
    payload: dict[str, Any] = Body(...),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Handle Kipps Voice Agent post-call outcome webhooks."""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    contact_obj = payload.get("contact") if isinstance(payload.get("contact"), dict) else {}

    phone = _first_non_empty(
        payload.get("end_user_number"),
        payload.get("to_phone_number"),
        payload.get("phone"),
        payload.get("to"),
        payload.get("contact_phone"),
        payload.get("from"),
        payload.get("customer_phone"),
        contact_obj.get("phone_number"),
        contact_obj.get("phone"),
        data.get("end_user_number"),
        data.get("to_phone_number"),
        data.get("phone"),
        data.get("to"),
        data.get("contact_phone"),
    )
    if not phone:
        raise HTTPException(status_code=422, detail="Missing customer phone in voice-outcome payload")

    outcome = _first_non_empty(
        payload.get("call_end_status"),
        payload.get("outcome"),
        payload.get("call_status"),
        payload.get("status"),
        data.get("call_end_status"),
        data.get("outcome"),
        data.get("call_status"),
        data.get("status"),
    )
    if not outcome:
        raise HTTPException(status_code=422, detail="Missing outcome in voice-outcome payload")

    transcript = None
    for candidate in (
        payload.get("call_transcript"),
        payload.get("transcript"),
        payload.get("summary"),
        payload.get("call_summary"),
        data.get("call_transcript"),
        data.get("transcript"),
        data.get("summary"),
    ):
        transcript = _extract_transcript_text(candidate)
        if transcript:
            break

    call_id = _first_non_empty(
        payload.get("room_name"),
        payload.get("call_id"),
        payload.get("id"),
        payload.get("sid"),
        data.get("room_name"),
        data.get("call_id"),
        data.get("id"),
    )

    settings = get_settings()
    kipps_client = get_kipps_client(db, settings=settings)
    svc = FollowUpService(db=db, kipps_client=kipps_client)
    try:
        result = svc.handle_voice_outcome(
            phone=phone,
            outcome=outcome,
            transcript=transcript,
            call_id=call_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _to_json_safe(result)


@router.get("/kipps/status")
def kipps_status(
    verify: bool = Query(default=False),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Return Kipps integration mode, daily live credit usage, webhook flags, and optional credential check."""
    settings = get_settings()
    used = get_today_live_call_count(db)
    cap = settings.KIPPS_MAX_DAILY_LIVE_CALLS

    credentials_check: Optional[dict[str, Any]] = None
    kipps_available_credits: Optional[Any] = None
    organization_name: Optional[str] = None
    if verify:
        kipps_client = get_kipps_client(db, settings=settings)
        try:
            credentials_check = kipps_client.verify_credentials()
            if isinstance(credentials_check, dict):
                kipps_available_credits = credentials_check.get("available_credits")
                organization_name = credentials_check.get("organization_name")
        except Exception as exc:
            credentials_check = {"valid": False, "error": str(exc)}

    response: dict[str, Any] = {
        "kipps_mode": settings.KIPPS_MODE,
        "voice_enabled": settings.KIPPS_VOICE_ENABLED,
        "daily_live_calls_used": used,
        "daily_live_calls_cap": cap,
        "remaining_live_calls": max(0, cap - used),
        "webhooks_configured": {
            "contacts_rest_api": bool(settings.KIPPS_API_KEY.strip()),
            "followup_campaign": bool(settings.KIPPS_FOLLOWUP_WEBHOOK_URL.strip()),
            "voice_campaign": bool(settings.KIPPS_VOICE_WEBHOOK_URL.strip()),
            "handoff_campaign": bool(settings.KIPPS_HANDOFF_WEBHOOK_URL.strip()),
            "crm_sync_webhook": bool(settings.KIPPS_CRM_SYNC_WEBHOOK_URL.strip()),
        },
        "credentials_check": credentials_check,
    }
    if verify:
        response["kipps_available_credits"] = kipps_available_credits
        response["organization_name"] = organization_name
    return response
