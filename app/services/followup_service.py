"""Automated follow-up scheduler, demo fast-forward, and voice fallback handler."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Union
from uuid import uuid4

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import BusinessConfig, Settings, get_settings, load_business_config
from app.db.models import ContactMirror, Conversation, FollowUp, KippsOutbox, utcnow
from app.db.session import normalize_phone
from app.integrations.kipps_client import (
    CreditLimitExceededError,
    KippsClient,
    LiveKippsClient,
    get_kipps_client,
    resolve_status_campaign_uuids,
)

logger = logging.getLogger(__name__)

_AUTO_LOST_NEXT_BEST_ACTION = (
    "Re-engage in 30 days or archive (follow-up sequence exhausted)"
)
_AUTO_LOST_AUDIT_TEXT = (
    "[Auto-Lifecycle -> LOST] Follow-up sequence exhausted with no customer response"
)

_SILENT_NUDGE_TEMPLATE = "opspilot_silent_buyer_nudge"
_DELIVERY_FAILURE_FALLBACK_TEMPLATE = "opspilot_delivery_failure_fallback"

_DELIVERY_STATUS_MAP: dict[str, str] = {
    "sent": "SENT",
    "delivered": "DELIVERED",
    "read": "READ",
    "replied": "REPLIED",
    "failed": "FAILED",
    "delivery_failed": "FAILED",
    "undelivered": "FAILED",
}

_DELIVERY_STATUS_RANK: dict[str, int] = {
    "SENT": 1,
    "DELIVERED": 2,
    "READ": 3,
    "REPLIED": 4,
    "FAILED": 0,
}


def normalize_delivery_status(raw: str) -> str:
    """Normalize webhook/Kipps WhatsappStatusMessage delivery status to canonical enum."""
    key = (raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    normalized = _DELIVERY_STATUS_MAP.get(key)
    if not normalized:
        raise ValueError(f"Unsupported delivery status: {raw!r}")
    return normalized


def _localized_silent_nudge_message(
    language: str, customer_name: str, quote_id: Optional[str]
) -> str:
    q_part = f" ({quote_id})" if quote_id else ""
    if language == "hi":
        return (
            f"नमस्ते {customer_name}, क्या आपने हमारा संदेश{q_part} देख लिया? "
            "अगर कोई प्रश्न हो या ऑर्डर आगे बढ़ाना हो तो कृपया रिप्लाई करें।"
        )
    if language == "mr":
        return (
            f"नमस्कार {customer_name}, तुम्ही आमचा संदेश{q_part} पाहिला का? "
            "काही प्रश्न असल्यास किंवा ऑर्डर पुढे न्यायची असल्यास कृपया रिप्लाय करा."
        )
    return (
        f"Hi {customer_name}, checking in on our message{q_part} — "
        "let us know if you have any questions or would like to confirm!"
    )
from app.models.schemas import (
    ConversationSummary,
    FollowUpChannel,
    FollowUpStatus,
    Intent,
    KippsContact,
    LeadStage,
)

_ACTIVE_FOLLOWUP_STAGES = frozenset(
    {
        LeadStage.QUALIFIED,
        LeadStage.QUOTATION_SENT,
        LeadStage.NEGOTIATION,
    }
)

_VOICE_REENGAGED_ADVANCE_FROM = frozenset(
    {
        LeadStage.NEW_LEAD,
        LeadStage.QUALIFIED,
        LeadStage.QUOTATION_SENT,
    }
)

_VOICE_SUCCESS_OUTCOMES = frozenset(
    {
        "completed",
        "success",
    }
)

_VOICE_FAILURE_OUTCOMES = frozenset(
    {
        "no answer",
        "missed_call",
        "cut mid ring",
        "call_cut",
        "voicemail",
        "answered but did not speak",
        "picked_unanswered",
        "failed",
    }
)


def _as_utc(dt: datetime) -> datetime:
    """Normalize naive or aware datetimes to UTC for safe SQLite/Postgres comparisons."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _serialize_followup(row: FollowUp) -> dict[str, Any]:
    return {
        "id": row.id,
        "phone": row.phone,
        "step_number": row.step_number,
        "channel": row.channel,
        "scheduled_for": _as_utc(row.scheduled_for).isoformat(),
        "message_template": row.message_template,
        "requires_template": bool(getattr(row, "requires_template", False)),
        "template_name": getattr(row, "template_name", None),
        "status": row.status,
        "delivery_status": getattr(row, "delivery_status", None),
        "delivered_at": _as_utc(row.delivered_at).isoformat() if getattr(row, "delivered_at", None) else None,
        "read_at": _as_utc(row.read_at).isoformat() if getattr(row, "read_at", None) else None,
        "replied_at": _as_utc(row.replied_at).isoformat() if getattr(row, "replied_at", None) else None,
        "created_at": _as_utc(row.created_at).isoformat(),
        "executed_at": _as_utc(row.executed_at).isoformat() if row.executed_at else None,
    }


def _localized_step1_message(language: str, context: dict[str, Any]) -> str:
    name = context.get("customer_name") or "Customer"
    product = context.get("product_name") or "our furniture products"
    quote_id = context.get("quote_id")
    payment_link_generated = bool(context.get("payment_link_generated"))
    appointment_booked = bool(context.get("appointment_booked"))

    if payment_link_generated:
        pay_url = context.get("payment_url") or ""
        amt = context.get("amount_inr")
        amt_str = f"₹{amt}" if amt is not None else "your order"
        if language == "hi":
            return (
                f"नमस्ते {name}, आपका {amt_str} का भुगतान अभी लंबित है। "
                f"कृपया इस लिंक से भुगतान पूरा करें: {pay_url}"
            ).strip()
        if language == "mr":
            return (
                f"नमस्कार {name}, तुमचे {amt_str} चे पेमेंट अद्याप प्रलंबित आहे. "
                f"कृपया या लिंकवरून पेमेंट पूर्ण करा: {pay_url}"
            ).strip()
        return (
            f"Hi {name}, gentle reminder that your payment of {amt_str} is pending. "
            f"You can complete it anytime via: {pay_url}"
        ).strip()

    if appointment_booked:
        slot = context.get("slot") or "your scheduled slot"
        apt_id = context.get("appointment_id") or ""
        apt_part = f" ({apt_id})" if apt_id else ""
        if language == "hi":
            return (
                f"नमस्ते {name}, आपकी शोरूम विज़िट{apt_part} {slot} के लिए निर्धारित है। "
                "हम आपका स्वागत करने के लिए उत्सुक हैं!"
            )
        if language == "mr":
            return (
                f"नमस्कार {name}, तुमची शोरूम भेट{apt_part} {slot} साठी निश्चित केली आहे. "
                "आम्ही तुमच्या स्वागतासाठी उत्सुक आहोत!"
            )
        return (
            f"Hi {name}, reminder for your showroom appointment{apt_part} at {slot}. "
            "Reply here if you need to reschedule!"
        )

    quote_part_en = f" (Quote {quote_id})" if quote_id else ""
    quote_part_hi = f" (कोटेशन {quote_id})" if quote_id else ""
    quote_part_mr = f" (कोटेशन {quote_id})" if quote_id else ""

    if language == "hi":
        return (
            f"नमस्ते {name}, {product}{quote_part_hi} के लिए आपकी पूछताछ पर विनम्र अनुस्मारक। "
            "क्या आप ऑर्डर आगे बढ़ाना चाहेंगे या कोई प्रश्न है?"
        )
    if language == "mr":
        return (
            f"नमस्कार {name}, {product}{quote_part_mr} साठीच्या तुमच्या चौकशीबाबत नम्र आठवण. "
            "तुम्हाला ऑर्डर पुढे न्यायची आहे का किंवा काही प्रश्न आहेत का?"
        )
    return (
        f"Hi {name}, following up on your interest in {product}{quote_part_en}. "
        "Let us know if you have any questions or would like to proceed!"
    )


def _localized_step2_message(language: str, context: dict[str, Any]) -> str:
    name = context.get("customer_name") or "Customer"
    product = context.get("product_name") or "your selected items"
    quote_id = context.get("quote_id")
    quote_part = f" ({quote_id})" if quote_id else ""

    if language == "hi":
        return (
            f"नमस्ते {name}, {product}{quote_part} का स्टॉक तेज़ी से बुक हो रहा है। "
            "अपनी डिलीवरी प्राथमिकता सुरक्षित करने के लिए कृपया हमें बताएं।"
        )
    if language == "mr":
        return (
            f"नमस्कार {name}, {product}{quote_part} चा स्टॉक वेगाने बुक होत आहे. "
            "तुमची डिलिव्हरी प्राधान्याने निश्चित करण्यासाठी कृपया आम्हाला कळवा."
        )
    return (
        f"Hi {name}, inventory for {product}{quote_part} is moving quickly. "
        "Reply if you'd like us to hold stock or schedule a showroom visit."
    )


class FollowUpService:
    """Manages persistent multi-step follow-up sequences, fast-forward demos, and voice callbacks."""

    def __init__(
        self,
        db: Session,
        kipps_client: Optional[KippsClient] = None,
        business_config: Optional[BusinessConfig] = None,
    ) -> None:
        self.db = db
        self.kipps_client = kipps_client or get_kipps_client(db)
        self.config = business_config or load_business_config()

    def _count_pending(self, norm_phone: str) -> int:
        stmt = select(func.count(FollowUp.id)).where(
            FollowUp.phone == norm_phone,
            FollowUp.status.in_((FollowUpStatus.PENDING.value, "SCHEDULED")),
        )
        return int(self.db.scalar(stmt) or 0)

    def _get_sequence_start_and_max_step(
        self, norm_phone: str
    ) -> tuple[Optional[datetime], int]:
        """Return (earliest_created_at, max_step_number) for the active/non-cancelled sequence."""
        rows = list(
            self.db.scalars(
                select(FollowUp).where(
                    FollowUp.phone == norm_phone,
                    FollowUp.status != FollowUpStatus.CANCELLED.value,
                )
            )
        )
        if not rows:
            return None, 0
        start_dt = min(_as_utc(r.created_at) for r in rows)
        max_step = max(int(r.step_number) for r in rows)
        return start_dt, max_step

    def _has_customer_reply_since(
        self, conv: Optional[Conversation], since_dt: Optional[datetime]
    ) -> bool:
        """Return True if an inbound customer message exists strictly after since_dt."""
        if conv is None or since_dt is None:
            return False
        try:
            msgs = json.loads(conv.messages_json or "[]")
        except json.JSONDecodeError:
            return False
        if not isinstance(msgs, list):
            return False
        cutoff = _as_utc(since_dt)
        for msg in msgs:
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            raw_ts = msg.get("timestamp")
            if not isinstance(raw_ts, str) or not raw_ts.strip():
                continue
            try:
                parsed = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
            except ValueError:
                continue
            if _as_utc(parsed) > cutoff:
                return True
        return False

    def _get_contact_stage(self, norm_phone: str) -> LeadStage:
        mirror = self.db.get(ContactMirror, norm_phone)
        if mirror is not None:
            try:
                contact = KippsContact.model_validate_json(mirror.data_json)
                return contact.stage
            except Exception:
                pass
        conv = self.db.scalar(
            select(Conversation)
            .where(Conversation.phone == norm_phone)
            .order_by(Conversation.updated_at.desc())
        )
        if conv is not None:
            try:
                return LeadStage(conv.stage)
            except ValueError:
                pass
        return LeadStage.QUALIFIED

    def _build_owner_summary(self, norm_phone: str, fallback_brief: str) -> ConversationSummary:
        conv = self.db.scalar(
            select(Conversation)
            .where(Conversation.phone == norm_phone)
            .order_by(Conversation.updated_at.desc())
        )
        if conv is not None and conv.summary_json:
            try:
                existing = ConversationSummary.model_validate_json(conv.summary_json)
                return existing.model_copy(
                    update={
                        "next_best_action": "Owner attention required: follow up directly with inactive/escalated lead.",
                        "owner_brief": f"{existing.owner_brief} | {fallback_brief}".strip(" |"),
                    }
                )
            except Exception:
                pass

        stage = self._get_contact_stage(norm_phone)
        mirror = self.db.get(ContactMirror, norm_phone)
        budget = None
        products: list[str] = []
        lead_score = 70
        if mirror is not None:
            try:
                contact = KippsContact.model_validate_json(mirror.data_json)
                budget = contact.budget_inr
                if contact.interested_product:
                    products = [contact.interested_product]
                lead_score = contact.lead_score
            except Exception:
                pass

        return ConversationSummary(
            intent=Intent.PRODUCT_ENQUIRY,
            budget_inr=budget,
            products=products,
            actions_taken=["owner_alert_triggered"],
            lead_score=lead_score,
            next_best_action="Owner attention required: call or message lead directly.",
            current_stage=stage,
            sentiment="neutral",
            owner_brief=fallback_brief,
        )

    def cancel_pending_followups(
        self, phone: str, reason: str = "customer_replied"
    ) -> int:
        """Cancel all PENDING / SCHEDULED follow-up jobs for a phone number."""
        norm_phone = normalize_phone(phone)
        rows = list(
            self.db.scalars(
                select(FollowUp).where(
                    FollowUp.phone == norm_phone,
                    FollowUp.status.in_((FollowUpStatus.PENDING.value, "SCHEDULED")),
                )
            )
        )
        if not rows:
            return 0

        now = utcnow()
        for row in rows:
            row.status = FollowUpStatus.CANCELLED.value
            row.executed_at = now
        mirror = self.db.get(ContactMirror, norm_phone)
        if mirror is not None:
            try:
                contact = KippsContact.model_validate_json(mirror.data_json)
                cf = {**contact.custom_fields, "last_followup_cancel_reason": reason}
                mirror.data_json = contact.model_copy(
                    update={"custom_fields": cf}
                ).model_dump_json()
            except Exception:
                pass
        self.db.commit()
        return len(rows)

    def schedule_sequence(
        self,
        phone: str,
        stage: Union[LeadStage, str],
        language: str,
        context: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Schedule the multi-step WhatsApp -> Voice -> Owner Alert follow-up sequence."""
        norm_phone = normalize_phone(phone)
        self.cancel_pending_followups(norm_phone, reason="rescheduled")

        lead_stage = stage if isinstance(stage, LeadStage) else LeadStage(str(stage))
        if lead_stage in (LeadStage.WON, LeadStage.LOST):
            return []

        payment_link_generated = bool(context.get("payment_link_generated"))
        appointment_booked = bool(context.get("appointment_booked"))
        if lead_stage not in _ACTIVE_FOLLOWUP_STAGES and not (
            payment_link_generated or appointment_booked
        ):
            return []

        lang = (language or "en").strip().lower()
        if lang not in ("en", "hi", "mr"):
            lang = "en"

        now = utcnow()
        step1_hours = 12 if (payment_link_generated or appointment_booked) else 24
        step1_msg = _localized_step1_message(lang, context)
        step2_msg = _localized_step2_message(lang, context)
        if payment_link_generated:
            step1_template = "opspilot_payment_reminder_12h"
        elif appointment_booked:
            step1_template = "opspilot_appointment_reminder_12h"
        else:
            step1_template = "opspilot_quote_reminder_24h"
        step2_template = "opspilot_offer_48h"

        customer_name = context.get("customer_name") or "Customer"
        product_name = context.get("product_name") or "Furniture Enquiry"
        quote_id = context.get("quote_id")
        voice_script_context = {
            "customer_name": customer_name,
            "language": lang,
            "product": product_name,
            "quote_id": quote_id,
            "total_inr": context.get("total_inr"),
            "stage": lead_stage.value,
            "business_name": self.config.business_name,
        }
        owner_alert_msg = (
            f"Inactive high-value lead alert for {customer_name} ({norm_phone}). "
            f"Stage: {lead_stage.value}, Product: {product_name}, "
            f"Quote: {quote_id or 'N/A'}."
        )

        specs = [
            (
                1,
                FollowUpChannel.WHATSAPP.value,
                now + timedelta(hours=step1_hours),
                step1_msg,
                True,
                step1_template,
            ),
            (
                2,
                FollowUpChannel.WHATSAPP.value,
                now + timedelta(hours=48),
                step2_msg,
                True,
                step2_template,
            ),
            (
                3,
                FollowUpChannel.VOICE.value,
                now + timedelta(hours=72),
                json.dumps(voice_script_context, ensure_ascii=False),
                False,
                None,
            ),
            (
                4,
                FollowUpChannel.OWNER_ALERT.value,
                now + timedelta(hours=76),
                owner_alert_msg,
                False,
                None,
            ),
        ]

        created_rows: list[FollowUp] = []
        for step_num, channel, scheduled_for, template, req_tpl, tpl_name in specs:
            row = FollowUp(
                id=f"fu_{uuid4().hex[:12]}",
                phone=norm_phone,
                step_number=step_num,
                channel=channel,
                scheduled_for=scheduled_for,
                message_template=template,
                requires_template=req_tpl,
                template_name=tpl_name,
                status=FollowUpStatus.PENDING.value,
            )
            self.db.add(row)
            created_rows.append(row)

        self.db.commit()
        return [_serialize_followup(row) for row in created_rows]

    def execute_followup_job(self, job_id: Union[str, int]) -> dict[str, Any]:
        """Execute a single PENDING follow-up job by ID and return an execution receipt."""
        job = self.db.get(FollowUp, str(job_id))
        if job is None:
            raise ValueError(f"FollowUp job {job_id!r} not found")

        if job.status not in (FollowUpStatus.PENDING.value, "SCHEDULED"):
            return {
                "job_id": job.id,
                "step_number": job.step_number,
                "channel": job.channel,
                "status": job.status,
                "phone": job.phone,
                "stage": self._get_contact_stage(job.phone).value,
                "auto_lost": False,
                "skipped": True,
                "action_result": None,
                "remaining_pending": self._count_pending(job.phone),
            }

        seq_start, max_step = self._get_sequence_start_and_max_step(job.phone)
        conv = self.db.scalar(
            select(Conversation)
            .where(Conversation.phone == job.phone)
            .order_by(Conversation.updated_at.desc())
        )
        current_stage = self._get_contact_stage(job.phone)
        final_stage = current_stage
        auto_lost_triggered = False
        action_result: Any = None
        is_owner_alert = job.channel == FollowUpChannel.OWNER_ALERT.value

        # Determine if completing this job exhausts the follow-up sequence with no reply
        other_pending_count = int(
            self.db.scalar(
                select(func.count(FollowUp.id)).where(
                    FollowUp.phone == job.phone,
                    FollowUp.id != job.id,
                    FollowUp.status.in_((FollowUpStatus.PENDING.value, "SCHEDULED")),
                )
            )
            or 0
        )
        will_exhaust_sequence = (
            other_pending_count == 0
            and (is_owner_alert or int(job.step_number) >= max_step)
            and current_stage not in (LeadStage.WON, LeadStage.LOST)
            and not self._has_customer_reply_since(conv, seq_start)
        )

        if job.channel == FollowUpChannel.WHATSAPP.value:
            action_result = self.kipps_client.send_whatsapp_message(
                job.phone,
                job.message_template,
                template_name=getattr(job, "template_name", None),
                requires_template=bool(getattr(job, "requires_template", False)),
            )
            job.status = FollowUpStatus.SENT.value
            if not getattr(job, "delivery_status", None):
                job.delivery_status = "SENT"
            if not will_exhaust_sequence:
                self.kipps_client.update_stage_and_tags(
                    phone=job.phone,
                    stage=current_stage,
                    add_tags=[f"Follow-up Sent (Step {job.step_number})"],
                    custom_fields={
                        "last_followup_step": job.step_number,
                        "last_template_name": getattr(job, "template_name", None),
                    },
                )

        elif job.channel == FollowUpChannel.VOICE.value:
            try:
                script_context = json.loads(job.message_template)
                if not isinstance(script_context, dict):
                    script_context = {"script": job.message_template}
            except json.JSONDecodeError:
                script_context = {"script": job.message_template}

            try:
                action_result = self.kipps_client.trigger_voice_call(
                    job.phone, script_context
                )
                job.status = FollowUpStatus.SENT.value
                if not getattr(job, "delivery_status", None):
                    job.delivery_status = "SENT"
                if not will_exhaust_sequence:
                    self.kipps_client.update_stage_and_tags(
                        phone=job.phone,
                        stage=current_stage,
                        add_tags=["Voice Fallback Triggered"],
                        custom_fields={"last_followup_step": job.step_number},
                    )
            except Exception as exc:
                err_msg = str(exc)
                is_disabled = "KIPPS_VOICE_ENABLED=false" in err_msg or "disabled" in err_msg.lower()
                job.status = (
                    FollowUpStatus.SKIPPED.value
                    if is_disabled
                    else FollowUpStatus.FAILED.value
                )
                action_result = {
                    "channel": "voice",
                    "phone": job.phone,
                    "status": "voice_skipped" if is_disabled else "voice_failed",
                    "error": err_msg,
                }

        elif is_owner_alert:
            summary = self._build_owner_summary(job.phone, job.message_template)
            if will_exhaust_sequence:
                summary = summary.model_copy(
                    update={
                        "current_stage": LeadStage.LOST,
                        "next_best_action": _AUTO_LOST_NEXT_BEST_ACTION,
                        "owner_brief": f"{summary.owner_brief} | Auto-Lifecycle -> LOST: follow-up sequence exhausted".strip(" |"),
                        "actions_taken": list(
                            dict.fromkeys([*summary.actions_taken, "auto_lost_exhausted"])
                        ),
                    }
                )
            action_result = self.kipps_client.handoff_to_human(job.phone, summary)
            # GAP-13: Never set escalated=True when closing to LOST (auto_lost) or already in terminal stage
            is_terminal = current_stage in (LeadStage.WON, LeadStage.LOST)
            if conv is not None:
                conv.escalated = False if (will_exhaust_sequence or is_terminal) else True
                conv.summary_json = summary.model_dump_json()
            job.status = FollowUpStatus.ESCALATED.value
            if not will_exhaust_sequence and not is_terminal:
                self.kipps_client.update_stage_and_tags(
                    phone=job.phone,
                    stage=current_stage,
                    add_tags=["Inactive Lead Escalated", "Needs Human Review"],
                    custom_fields={
                        "inactive_lead_escalated": True,
                        "next_best_action": summary.next_best_action,
                        "owner_brief": summary.owner_brief,
                    },
                )

        else:
            job.status = FollowUpStatus.SENT.value
            if not getattr(job, "delivery_status", None):
                job.delivery_status = "SENT"
            action_result = {"status": "unknown_channel_noop", "channel": job.channel}

        job.executed_at = utcnow()

        if will_exhaust_sequence:
            auto_lost_triggered = True
            final_stage = LeadStage.LOST
            now_iso = job.executed_at.isoformat()
            lost_summary = self._build_owner_summary(job.phone, job.message_template).model_copy(
                update={
                    "current_stage": LeadStage.LOST,
                    "next_best_action": _AUTO_LOST_NEXT_BEST_ACTION,
                    "actions_taken": list(
                        dict.fromkeys(["owner_alert_triggered", "auto_lost_exhausted"])
                    ),
                }
            )
            if "Auto-Lifecycle -> LOST" not in lost_summary.owner_brief:
                lost_summary = lost_summary.model_copy(
                    update={
                        "owner_brief": f"{lost_summary.owner_brief} | Auto-Lifecycle -> LOST: follow-up sequence exhausted".strip(" |")
                    }
                )
            if conv is not None:
                conv.stage = LeadStage.LOST.value
                conv.summary_json = lost_summary.model_dump_json()
                try:
                    msgs = json.loads(conv.messages_json or "[]")
                    if not isinstance(msgs, list):
                        msgs = []
                except json.JSONDecodeError:
                    msgs = []
                msgs.append(
                    {
                        "role": "system",
                        "author": "auto_lifecycle",
                        "text": _AUTO_LOST_AUDIT_TEXT,
                        "timestamp": now_iso,
                    }
                )
                conv.messages_json = json.dumps(msgs, ensure_ascii=False)
                try:
                    trace = json.loads(conv.trace_json or "[]")
                    if not isinstance(trace, list):
                        trace = []
                except json.JSONDecodeError:
                    trace = []
                trace.append(
                    {
                        "node": "auto_lifecycle_lost",
                        "status": "ok",
                        "duration_ms": 0.0,
                        "detail": _AUTO_LOST_AUDIT_TEXT,
                    }
                )
                conv.trace_json = json.dumps(trace, ensure_ascii=False)

            self.db.commit()

            add_tags = ["Auto-Lost"]
            if is_owner_alert:
                add_tags.append("Inactive Lead Escalated")
            elif job.channel == FollowUpChannel.WHATSAPP.value:
                add_tags.append(f"Follow-up Sent (Step {job.step_number})")
            elif job.channel == FollowUpChannel.VOICE.value and job.status == FollowUpStatus.SENT.value:
                add_tags.append("Voice Fallback Triggered")

            try:
                self.kipps_client.update_stage_and_tags(
                    phone=job.phone,
                    stage=LeadStage.LOST,
                    add_tags=add_tags,
                    custom_fields={
                        "inactive_lead_escalated": is_owner_alert,
                        "auto_lost_reason": "followup_sequence_exhausted",
                        "last_followup_step": job.step_number,
                        "next_best_action": _AUTO_LOST_NEXT_BEST_ACTION,
                        "owner_brief": lost_summary.owner_brief,
                    },
                )
            except (httpx.HTTPError, ValueError, CreditLimitExceededError) as exc:
                logger.warning(
                    "Kipps CRM sync warning during auto-LOST for %s: %s",
                    job.phone,
                    exc,
                )
        else:
            self.db.commit()

        return {
            "job_id": job.id,
            "step_number": job.step_number,
            "channel": job.channel,
            "status": job.status,
            "phone": job.phone,
            "stage": final_stage.value,
            "auto_lost": auto_lost_triggered,
            "action_result": action_result,
            "remaining_pending": self._count_pending(job.phone),
        }

    def run_due_followups(
        self, now: Optional[datetime] = None
    ) -> list[dict[str, Any]]:
        """Execute all PENDING follow-up jobs whose scheduled_for <= now."""
        effective_now = _as_utc(now or utcnow())
        pending_rows = list(
            self.db.scalars(
                select(FollowUp)
                .where(FollowUp.status == FollowUpStatus.PENDING.value)
                .order_by(FollowUp.scheduled_for.asc(), FollowUp.step_number.asc())
            )
        )
        due_rows = [
            row for row in pending_rows if _as_utc(row.scheduled_for) <= effective_now
        ]
        receipts: list[dict[str, Any]] = []
        for row in due_rows:
            receipts.append(self.execute_followup_job(row.id))
        return receipts

    def fast_forward_next(self, phone: str, steps: int = 1) -> list[dict[str, Any]]:
        """Demo clock accelerator: immediately execute the next `steps` PENDING jobs for `phone`."""
        if steps < 1:
            raise ValueError("steps must be at least 1")
        norm_phone = normalize_phone(phone)
        pending_rows = list(
            self.db.scalars(
                select(FollowUp)
                .where(
                    FollowUp.phone == norm_phone,
                    FollowUp.status == FollowUpStatus.PENDING.value,
                )
                .order_by(FollowUp.step_number.asc(), FollowUp.scheduled_for.asc())
                .limit(steps)
            )
        )
        if not pending_rows:
            return []

        receipts: list[dict[str, Any]] = []
        for row in pending_rows:
            receipts.append(self.execute_followup_job(row.id))
        return receipts

    def handle_voice_outcome(
        self,
        phone: str,
        outcome: str,
        transcript: Optional[str] = None,
        call_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Process Kipps Voice Agent post-call webhook outcome."""
        norm_phone = normalize_phone(phone)
        outcome_norm = (outcome or "").strip().lower()
        if not outcome_norm:
            raise ValueError("Voice outcome must be non-empty")

        if outcome_norm == "started":
            return {
                "status": "ignored",
                "reason": "call_in_progress",
                "phone": norm_phone,
                "outcome": outcome_norm,
                "escalated": False,
            }

        contact = self.kipps_client.get_contact_by_phone(norm_phone)
        if contact is None:
            contact = self.kipps_client.upsert_contact(
                KippsContact(phone=norm_phone, stage=LeadStage.QUALIFIED)
            )
        current_stage = contact.stage

        conv = self.db.scalar(
            select(Conversation)
            .where(Conversation.phone == norm_phone)
            .order_by(Conversation.updated_at.desc())
        )
        messages: list[dict[str, Any]] = []
        if conv is not None:
            try:
                loaded = json.loads(conv.messages_json or "[]")
                if isinstance(loaded, list):
                    messages = loaded
            except json.JSONDecodeError:
                messages = []

        voice_note_text = (
            f"[Voice Call Outcome: {outcome_norm}]"
            + (f" (call_id={call_id})" if call_id else "")
            + (f" Summary: {transcript}" if transcript else "")
        )
        messages.append(
            {
                "role": "system",
                "channel": "voice",
                "outcome": outcome_norm,
                "call_id": call_id,
                "text": voice_note_text,
                "timestamp": utcnow().isoformat(),
            }
        )

        if outcome_norm in _VOICE_SUCCESS_OUTCOMES:
            cancelled = self.cancel_pending_followups(
                norm_phone, reason="voice_reengaged"
            )
            target_stage = (
                LeadStage.NEGOTIATION
                if current_stage in _VOICE_REENGAGED_ADVANCE_FROM
                else current_stage
            )
            voice_nba = (
                f"Follow up on re-engaged voice call ({outcome_norm}) and confirm next step."
            )
            voice_brief = (
                f"Voice call completed for {norm_phone}"
                + (f" (call_id={call_id})" if call_id else "")
                + (f". Notes: {transcript}" if transcript else ".")
            )
            updated_contact = self.kipps_client.update_stage_and_tags(
                phone=norm_phone,
                stage=target_stage,
                add_tags=["Voice Re-engaged"],
                custom_fields={
                    "last_voice_outcome": outcome_norm,
                    "last_voice_call_id": call_id,
                    "last_voice_transcript": transcript,
                    "next_best_action": voice_nba,
                    "owner_brief": voice_brief,
                },
            )
            if conv is None:
                conv = Conversation(
                    id=f"conv_{uuid4().hex[:12]}",
                    phone=norm_phone,
                    stage=target_stage.value,
                    language="en",
                    messages_json=json.dumps(messages, ensure_ascii=False),
                    trace_json="[]",
                    summary_json=None,
                    escalated=False,
                )
                self.db.add(conv)
            else:
                conv.stage = target_stage.value
                conv.messages_json = json.dumps(messages, ensure_ascii=False)
            self.db.commit()

            return {
                "phone": norm_phone,
                "outcome": outcome_norm,
                "action": "voice_reengaged",
                "stage": target_stage.value,
                "cancelled_followups": cancelled,
                "escalated": False,
                "tags_applied": ["Voice Re-engaged"],
                "contact": updated_contact.model_dump(mode="json"),
            }

        # GAP-13: Never escalate terminal stages (WON / LOST) on missed/failed voice calls
        if current_stage in (LeadStage.WON, LeadStage.LOST):
            cancelled = self.cancel_pending_followups(
                norm_phone, reason=f"voice_{outcome_norm}"
            )
            if conv is not None:
                conv.messages_json = json.dumps(messages, ensure_ascii=False)
            self.db.commit()
            return {
                "phone": norm_phone,
                "outcome": outcome_norm,
                "action": "terminal_stage_ignored",
                "stage": current_stage.value,
                "cancelled_followups": cancelled,
                "escalated": False,
                "tags_applied": [],
                "contact": contact.model_dump(mode="json"),
            }

        # Failed / unanswered voice call -> immediate OWNER_ALERT & cancel remaining pending
        failure_brief = (
            f"Voice fallback outcome '{outcome_norm}' for {norm_phone}"
            + (f" (call_id={call_id})" if call_id else "")
            + (f". Notes: {transcript}" if transcript else ".")
        )
        summary = self._build_owner_summary(norm_phone, failure_brief)
        handoff_result = self.kipps_client.handoff_to_human(norm_phone, summary)
        updated_contact = self.kipps_client.update_stage_and_tags(
            phone=norm_phone,
            stage=current_stage,
            add_tags=["Voice Unanswered", "Needs Human Review"],
            custom_fields={
                "last_voice_outcome": outcome_norm,
                "last_voice_call_id": call_id,
                "next_best_action": summary.next_best_action,
                "owner_brief": summary.owner_brief,
            },
        )
        cancelled = self.cancel_pending_followups(
            norm_phone, reason=f"voice_{outcome_norm}"
        )

        if conv is None:
            conv = Conversation(
                id=f"conv_{uuid4().hex[:12]}",
                phone=norm_phone,
                stage=current_stage.value,
                language="en",
                messages_json=json.dumps(messages, ensure_ascii=False),
                trace_json="[]",
                summary_json=summary.model_dump_json(),
                escalated=True,
            )
            self.db.add(conv)
        else:
            conv.messages_json = json.dumps(messages, ensure_ascii=False)
            conv.summary_json = summary.model_dump_json()
            conv.escalated = True
        self.db.commit()

        return {
            "phone": norm_phone,
            "outcome": outcome_norm,
            "action": "owner_alert_escalated",
            "stage": current_stage.value,
            "cancelled_followups": cancelled,
            "escalated": True,
            "tags_applied": ["Voice Unanswered", "Needs Human Review"],
            "handoff_result": handoff_result,
            "contact": updated_contact.model_dump(mode="json"),
        }

    @staticmethod
    def _append_delivery_audit(
        conv: Optional[Conversation], text: str, ts_iso: str, status_tag: str
    ) -> None:
        if conv is None:
            return
        try:
            msgs = json.loads(conv.messages_json or "[]")
            if not isinstance(msgs, list):
                msgs = []
        except json.JSONDecodeError:
            msgs = []
        msgs.append(
            {
                "role": "system",
                "author": "delivery_event",
                "text": text,
                "timestamp": ts_iso,
            }
        )
        conv.messages_json = json.dumps(msgs, ensure_ascii=False)
        try:
            trace = json.loads(conv.trace_json or "[]")
            if not isinstance(trace, list):
                trace = []
        except json.JSONDecodeError:
            trace = []
        trace.append(
            {
                "node": "delivery_status_event",
                "status": status_tag,
                "duration_ms": 0.0,
                "detail": text,
            }
        )
        conv.trace_json = json.dumps(trace, ensure_ascii=False)

    def _update_outbox_delivery(
        self,
        norm_phone: str,
        delivery_status: str,
        ts_iso: str,
        *,
        quote_id: Optional[str] = None,
        campaign_id: Optional[str] = None,
        message_id: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> Optional[KippsOutbox]:
        outbox_row = self.db.scalar(
            select(KippsOutbox)
            .where(KippsOutbox.phone == norm_phone)
            .order_by(KippsOutbox.id.desc())
        )
        if outbox_row is not None:
            try:
                payload = json.loads(outbox_row.payload_json or "{}")
                if not isinstance(payload, dict):
                    payload = {}
            except json.JSONDecodeError:
                payload = {}
            payload["delivery_status"] = delivery_status
            payload["delivery_updated_at"] = ts_iso
            if delivery_status == "DELIVERED":
                payload.setdefault("delivered_at", ts_iso)
            elif delivery_status == "READ":
                payload.setdefault("delivered_at", ts_iso)
                payload["read_at"] = ts_iso
            elif delivery_status == "REPLIED":
                payload["replied_at"] = ts_iso
            elif delivery_status == "FAILED":
                payload["status"] = "FAILED"
                payload["error_message"] = error_message or "delivery_failed"
            if quote_id:
                payload["quote_id"] = quote_id
            if campaign_id:
                payload["campaign_id"] = campaign_id
            if message_id:
                payload["message_id"] = message_id
            outbox_row.payload_json = json.dumps(payload, ensure_ascii=False)
            return outbox_row

        if delivery_status == "FAILED":
            entry: dict[str, Any] = {
                "channel": "whatsapp",
                "phone": norm_phone,
                "status": "FAILED",
                "delivery_status": "FAILED",
                "error_message": error_message or "delivery_failed",
                "quote_id": quote_id or "",
                "campaign_id": campaign_id or "",
                "message_id": message_id or "",
                "timestamp": ts_iso,
            }
            new_row = KippsOutbox(
                mode="live",
                channel="whatsapp",
                phone=norm_phone,
                payload_json=json.dumps(entry, ensure_ascii=False),
            )
            self.db.add(new_row)
            return new_row
        return None

    def handle_delivery_status(
        self,
        phone: str,
        status: str,
        *,
        quote_id: Optional[str] = None,
        campaign_id: Optional[str] = None,
        message_id: Optional[str] = None,
        timestamp: Optional[datetime] = None,
        error_message: Optional[str] = None,
        settings: Optional[Settings] = None,
    ) -> dict[str, Any]:
        """Process WhatsApp delivery/read/reply/failure events and drive event-based follow-ups."""
        cfg = settings or get_settings()
        norm_phone = normalize_phone(phone)
        norm_status = normalize_delivery_status(status)
        event_dt = _as_utc(timestamp or utcnow())
        ts_iso = event_dt.isoformat()
        silent_hours = max(1, int(cfg.SILENT_AFTER_DELIVERY_HOURS))

        conv = self.db.scalar(
            select(Conversation)
            .where(Conversation.phone == norm_phone)
            .order_by(Conversation.updated_at.desc())
        )
        current_stage = self._get_contact_stage(norm_phone)
        mirror = self.db.get(ContactMirror, norm_phone)
        customer_name = "Customer"
        if mirror is not None:
            try:
                contact = KippsContact.model_validate_json(mirror.data_json)
                if contact.name:
                    customer_name = contact.name
            except Exception:
                pass
        language = (conv.language if conv is not None else "en") or "en"
        if language in ("hi_latn", "hi"):
            base_lang = "hi"
        elif language in ("mr_latn", "mr"):
            base_lang = "mr"
        else:
            base_lang = "en"

        # Find latest relevant FollowUp row (prefer active/sent over cancelled)
        target_fu = self.db.scalar(
            select(FollowUp)
            .where(
                FollowUp.phone == norm_phone,
                FollowUp.status.in_(
                    (
                        FollowUpStatus.SENT.value,
                        FollowUpStatus.ESCALATED.value,
                        FollowUpStatus.PENDING.value,
                        "SCHEDULED",
                    )
                ),
            )
            .order_by(FollowUp.executed_at.desc(), FollowUp.created_at.desc())
        )
        if target_fu is None:
            target_fu = self.db.scalar(
                select(FollowUp)
                .where(FollowUp.phone == norm_phone)
                .order_by(FollowUp.created_at.desc())
            )

        def _apply_status(row: Optional[FollowUp], new_st: str) -> None:
            if row is None:
                return
            if new_st == "FAILED":
                row.delivery_status = "FAILED"
                return
            old_rank = _DELIVERY_STATUS_RANK.get(row.delivery_status or "", -1)
            new_rank = _DELIVERY_STATUS_RANK.get(new_st, 0)
            if new_rank >= old_rank:
                row.delivery_status = new_st
            if new_st == "DELIVERED":
                if row.delivered_at is None:
                    row.delivered_at = event_dt
            elif new_st == "READ":
                if row.delivered_at is None:
                    row.delivered_at = event_dt
                if row.read_at is None:
                    row.read_at = event_dt
            elif new_st == "REPLIED":
                if row.replied_at is None:
                    row.replied_at = event_dt

        prev_target_delivery_status = (
            target_fu.delivery_status if target_fu is not None else None
        )
        _apply_status(target_fu, norm_status)
        self._update_outbox_delivery(
            norm_phone,
            norm_status,
            ts_iso,
            quote_id=quote_id,
            campaign_id=campaign_id,
            message_id=message_id,
            error_message=error_message,
        )

        armed_followup: Optional[dict[str, Any]] = None
        fallback_followup: Optional[dict[str, Any]] = None
        cancelled_count = 0
        audit_note = ""

        if norm_status == "SENT":
            audit_note = "[Delivery Event -> SENT] Outbound WhatsApp message sent"
            self._append_delivery_audit(conv, audit_note, ts_iso, "ok")

        elif norm_status in ("DELIVERED", "READ"):
            is_escalated = bool(conv is not None and conv.escalated)
            existing_nudge = self.db.scalar(
                select(FollowUp).where(
                    FollowUp.phone == norm_phone,
                    FollowUp.template_name == _SILENT_NUDGE_TEMPLATE,
                    FollowUp.status.in_((FollowUpStatus.PENDING.value, "SCHEDULED")),
                )
            )
            pending_standard_step = self.db.scalar(
                select(FollowUp)
                .where(
                    FollowUp.phone == norm_phone,
                    FollowUp.step_number >= 1,
                    FollowUp.status.in_((FollowUpStatus.PENDING.value, "SCHEDULED")),
                )
                .order_by(FollowUp.step_number.asc(), FollowUp.scheduled_for.asc())
            )
            if existing_nudge is not None:
                _apply_status(existing_nudge, norm_status)
                audit_note = (
                    f"[Delivery Event -> {norm_status}] Updated delivery status "
                    "(silent-buyer nudge already armed)"
                )
                self._append_delivery_audit(conv, audit_note, ts_iso, "ok")
            elif is_escalated:
                # GAP-12: Never arm silent-buyer nudges while escalated
                audit_note = (
                    f"[Delivery Event -> {norm_status}] Recorded status "
                    "(skipped nudge; conversation is escalated)"
                )
                self._append_delivery_audit(conv, audit_note, ts_iso, "ok")
            elif (
                current_stage not in (LeadStage.WON, LeadStage.LOST)
                and not self._has_customer_reply_since(conv, event_dt)
            ):
                if pending_standard_step is not None:
                    # GAP-12: Reschedule existing pending Step 1 instead of spawning parallel step=0
                    prior_step_status = (
                        prev_target_delivery_status
                        if pending_standard_step is target_fu
                        else pending_standard_step.delivery_status
                    )
                    already_armed = prior_step_status in ("DELIVERED", "READ")
                    _apply_status(pending_standard_step, norm_status)
                    if already_armed:
                        audit_note = (
                            f"[Delivery Event -> {norm_status}] Updated delivery status "
                            f"on follow-up step {pending_standard_step.step_number}"
                        )
                    else:
                        pending_standard_step.scheduled_for = event_dt + timedelta(hours=silent_hours)
                        self.db.flush()
                        armed_followup = _serialize_followup(pending_standard_step)
                        audit_note = (
                            f"[Delivery Event -> {norm_status}] Rescheduled follow-up step "
                            f"{pending_standard_step.step_number} to +{silent_hours}h"
                        )
                    self._append_delivery_audit(conv, audit_note, ts_iso, "ok")
                else:
                    nudge_msg = _localized_silent_nudge_message(base_lang, customer_name, quote_id)
                    nudge_row = FollowUp(
                        id=f"fu_{uuid4().hex[:12]}",
                        phone=norm_phone,
                        step_number=0,
                        channel=FollowUpChannel.WHATSAPP.value,
                        scheduled_for=event_dt + timedelta(hours=silent_hours),
                        message_template=nudge_msg,
                        requires_template=True,
                        template_name=_SILENT_NUDGE_TEMPLATE,
                        status=FollowUpStatus.PENDING.value,
                        delivery_status=norm_status,
                        delivered_at=event_dt,
                        read_at=event_dt if norm_status == "READ" else None,
                    )
                    self.db.add(nudge_row)
                    self.db.flush()
                    armed_followup = _serialize_followup(nudge_row)
                    audit_note = (
                        f"[Delivery Event -> {norm_status}] Armed silent-buyer nudge "
                        f"(+{silent_hours}h if no reply)"
                    )
                    self._append_delivery_audit(conv, audit_note, ts_iso, "ok")
            else:
                audit_note = (
                    f"[Delivery Event -> {norm_status}] Recorded status "
                    f"(no nudge armed; stage={current_stage.value})"
                )
                self._append_delivery_audit(conv, audit_note, ts_iso, "ok")

        elif norm_status == "REPLIED":
            # Mark any recently delivered/read/sent rows as REPLIED so UI & metrics reflect recovery
            recent_rows = list(
                self.db.scalars(
                    select(FollowUp).where(
                        FollowUp.phone == norm_phone,
                        FollowUp.status.in_(
                            (
                                FollowUpStatus.SENT.value,
                                FollowUpStatus.ESCALATED.value,
                                FollowUpStatus.PENDING.value,
                                "SCHEDULED",
                            )
                        ),
                    )
                )
            )
            for row in recent_rows:
                _apply_status(row, "REPLIED")
            self.db.commit()
            cancelled_count = self.cancel_pending_followups(
                norm_phone, reason="delivery_replied_event"
            )
            audit_note = (
                f"[Delivery Event -> REPLIED] Cancelled {cancelled_count} pending "
                "follow-up(s) (buyer replied)"
            )
            self._append_delivery_audit(conv, audit_note, ts_iso, "ok")

        elif norm_status == "FAILED":
            reason_str = (error_message or "delivery_failed").strip()
            existing_fallback = self.db.scalar(
                select(FollowUp).where(
                    FollowUp.phone == norm_phone,
                    FollowUp.template_name == _DELIVERY_FAILURE_FALLBACK_TEMPLATE,
                    FollowUp.status.in_((FollowUpStatus.PENDING.value, "SCHEDULED")),
                )
            )
            if current_stage not in (LeadStage.WON, LeadStage.LOST) and existing_fallback is None:
                if cfg.KIPPS_VOICE_ENABLED:
                    fb_channel = FollowUpChannel.VOICE.value
                    fb_template = json.dumps(
                        {
                            "customer_name": customer_name,
                            "language": base_lang,
                            "quote_id": quote_id,
                            "reason": f"WhatsApp delivery failed: {reason_str}",
                            "business_name": self.config.business_name,
                        },
                        ensure_ascii=False,
                    )
                else:
                    fb_channel = FollowUpChannel.OWNER_ALERT.value
                    fb_template = (
                        f"WhatsApp delivery FAILED for {customer_name} ({norm_phone}). "
                        f"Reason: {reason_str}. Quote: {quote_id or 'N/A'}."
                    )
                fb_row = FollowUp(
                    id=f"fu_{uuid4().hex[:12]}",
                    phone=norm_phone,
                    step_number=0,
                    channel=fb_channel,
                    scheduled_for=event_dt,
                    message_template=fb_template,
                    requires_template=False,
                    template_name=_DELIVERY_FAILURE_FALLBACK_TEMPLATE,
                    status=FollowUpStatus.PENDING.value,
                    delivery_status="FAILED",
                )
                self.db.add(fb_row)
                self.db.flush()
                fallback_followup = _serialize_followup(fb_row)
                audit_note = (
                    f"[Delivery Event -> FAILED] WhatsApp delivery failed ({reason_str}); "
                    f"queued {fb_channel} fallback"
                )
            else:
                audit_note = (
                    f"[Delivery Event -> FAILED] WhatsApp delivery failed ({reason_str})"
                )
            self._append_delivery_audit(conv, audit_note, ts_iso, "warning")

        self.db.commit()

        return {
            "phone": norm_phone,
            "delivery_status": norm_status,
            "timestamp": ts_iso,
            "quote_id": quote_id,
            "campaign_id": campaign_id,
            "message_id": message_id,
            "armed_followup": armed_followup,
            "fallback_followup": fallback_followup,
            "cancelled_followups": cancelled_count,
            "audit_note": audit_note,
        }

    def sync_kipps_delivery_statuses(
        self,
        kipps_client: Optional[KippsClient] = None,
        settings: Optional[Settings] = None,
        campaign_uuids: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Poll Kipps `GET /campaign/whatsapp-status/{campaign_uuid}/` and replay receipts idempotently."""
        cfg = settings or get_settings()
        client = kipps_client or self.kipps_client
        uuids = resolve_status_campaign_uuids(cfg, explicit_uuids=campaign_uuids)

        # Preload local UUID -> phone mappings from KippsOutbox and ContactMirror
        outbox_uuid_map: dict[str, str] = {}
        for ob in self.db.scalars(select(KippsOutbox).order_by(KippsOutbox.id.desc())):
            try:
                payload = json.loads(ob.payload_json or "{}")
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            candidates: list[Any] = [
                payload.get("uuid"),
                payload.get("lead_id"),
                payload.get("lead_uuid"),
                payload.get("contact_id"),
            ]
            resp_ids = payload.get("response_ids")
            if isinstance(resp_ids, dict):
                candidates.extend(
                    resp_ids.get(k) for k in ("uuid", "lead_id", "lead_uuid", "contact_id")
                )
            for cid in candidates:
                cstr = str(cid or "").strip()
                if cstr and cstr not in outbox_uuid_map:
                    outbox_uuid_map[cstr] = ob.phone

        mirror_uuid_map: dict[str, str] = {}
        for row in self.db.scalars(select(ContactMirror)):
            mid = (row.kipps_contact_id or "").strip()
            if mid:
                mirror_uuid_map[mid] = row.phone

        remote_uuid_cache: dict[str, Optional[str]] = {}
        records_seen = 0
        processed = 0
        read_events = 0
        replied_events = 0
        failed_events = 0
        unmatched = 0
        errors: list[dict[str, str]] = []

        for camp_uuid in uuids:
            items = client.fetch_campaign_whatsapp_statuses(camp_uuid)
            err = getattr(client, "last_status_error", None)
            if err:
                errors.append({"campaign_uuid": camp_uuid, "error": str(err)})
                continue

            for item in items:
                if not isinstance(item, dict):
                    continue
                records_seen += 1

                ws_obj = (
                    item.get("whatsapp_message_status")
                    if isinstance(item.get("whatsapp_message_status"), dict)
                    else {}
                )
                raw_status = (
                    ws_obj.get("delivery_status")
                    or item.get("delivery_status")
                    or item.get("status")
                    or ""
                )
                raw_status_str = str(raw_status).strip()
                if not raw_status_str:
                    continue

                raw_ts = (
                    ws_obj.get("created_at")
                    or item.get("created_at")
                    or item.get("timestamp")
                )
                event_ts: Optional[datetime] = None
                if isinstance(raw_ts, str) and raw_ts.strip():
                    try:
                        event_ts = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
                    except ValueError:
                        event_ts = None

                error_msg = ws_obj.get("error_message") or item.get("error_message")
                item_uuid = str(
                    item.get("uuid")
                    or item.get("lead_uuid")
                    or item.get("lead_id")
                    or item.get("contact_id")
                    or ""
                ).strip()

                # Deterministic 4-step phone resolution chain
                resolved_phone: Optional[str] = None
                contact_obj = item.get("contact") if isinstance(item.get("contact"), dict) else {}
                for direct in (
                    item.get("phone"),
                    item.get("phone_number"),
                    contact_obj.get("phone_number"),
                    contact_obj.get("phone"),
                ):
                    if isinstance(direct, str) and direct.strip():
                        try:
                            resolved_phone = normalize_phone(direct.strip())
                            break
                        except ValueError:
                            continue

                if not resolved_phone and item_uuid:
                    resolved_phone = outbox_uuid_map.get(item_uuid)

                if not resolved_phone and item_uuid:
                    resolved_phone = mirror_uuid_map.get(item_uuid)

                if (
                    not resolved_phone
                    and item_uuid
                    and isinstance(client, LiveKippsClient)
                ):
                    if item_uuid not in remote_uuid_cache:
                        remote_uuid_cache[item_uuid] = client.fetch_contact_phone_by_uuid(
                            item_uuid
                        )
                    resolved_phone = remote_uuid_cache[item_uuid]

                if not resolved_phone:
                    unmatched += 1
                    continue

                try:
                    res = self.handle_delivery_status(
                        phone=resolved_phone,
                        status=raw_status_str,
                        campaign_id=camp_uuid,
                        message_id=item_uuid or None,
                        timestamp=event_ts,
                        error_message=str(error_msg) if error_msg else None,
                        settings=cfg,
                    )
                except ValueError as exc:
                    errors.append(
                        {"campaign_uuid": camp_uuid, "error": str(exc)}
                    )
                    continue

                processed += 1
                norm_st = res["delivery_status"]
                if norm_st == "READ":
                    read_events += 1
                elif norm_st == "REPLIED":
                    replied_events += 1
                elif norm_st == "FAILED":
                    failed_events += 1

        return {
            "mode": cfg.KIPPS_MODE,
            "campaigns_polled": uuids,
            "records_seen": records_seen,
            "processed": processed,
            "read_events": read_events,
            "replied_events": replied_events,
            "failed_events": failed_events,
            "unmatched": unmatched,
            "errors": errors,
        }
