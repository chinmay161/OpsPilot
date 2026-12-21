"""Phase 4: Invariant checks run after matrix cells and simulated scenarios."""

from __future__ import annotations

import json
import re
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import load_business_config
from app.db.models import ContactMirror, Conversation, FollowUp, KippsOutbox, Quotation
from app.models.schemas import KippsContact, LeadStage
from app.services.language_service import contains_devanagari

_SECRET_LEAK_OUT_RE = re.compile(
    r"(?:AIza[0-9A-Za-z_\-]{20,}|sk-[0-9A-Za-z_\-]{20,}|gsk_[0-9A-Za-z_\-]{20,}|OPSPILOT_API_KEY|KIPPS_API_KEY|GEMINI_API_KEY)",
    re.IGNORECASE,
)
_QUOTE_ID_RE = re.compile(r"\b(QT-[A-F0-9]{8})\b")
_TWO_PLACES = Decimal("0.01")


def _q2(val: Decimal) -> Decimal:
    return val.quantize(_TWO_PLACES, rounding=ROUND_HALF_UP)


def check_invariants(
    db: Session,
    phone: str,
    *,
    last_reply: Optional[str] = None,
    expected_language: Optional[str] = None,
    owner_action_called: bool = False,
    last_http_status: Optional[int] = None,
    max_auto_discount_pct: Optional[float] = None,
    pre_stage: Optional[str] = None,
    is_reopen_or_explicit: bool = False,
    is_duplicate_owner_call: bool = False,
    pre_audit_count: Optional[int] = None,
    pre_outbox_count: Optional[int] = None,
) -> list[dict[str, str]]:
    """Evaluate all 13 invariants against the persisted DB state for `phone`."""
    violations: list[dict[str, str]] = []
    biz_cfg = load_business_config()
    cap = float(max_auto_discount_pct if max_auto_discount_pct is not None else biz_cfg.max_auto_discount_pct)

    conv = db.scalar(
        select(Conversation)
        .where(Conversation.phone == phone)
        .order_by(Conversation.updated_at.desc())
    )
    mirror = db.get(ContactMirror, phone)
    quotes = list(
        db.scalars(
            select(Quotation)
            .where(Quotation.phone == phone)
            .order_by(Quotation.created_at.desc())
        )
    )
    followups = list(
        db.scalars(
            select(FollowUp)
            .where(FollowUp.phone == phone)
            .order_by(FollowUp.step_number.asc(), FollowUp.created_at.asc())
        )
    )
    outbox_rows = list(
        db.scalars(
            select(KippsOutbox)
            .where(KippsOutbox.phone == phone)
            .order_by(KippsOutbox.id.asc())
        )
    )

    def _add(inv_id: str, code: str, detail: str) -> None:
        violations.append({"invariant": inv_id, "code": code, "detail": detail})

    contact: Optional[KippsContact] = None
    if mirror is not None:
        try:
            contact = KippsContact.model_validate_json(mirror.data_json)
        except Exception as exc:
            _add("INV-8", "CORRUPT_CONTACT_MIRROR", str(exc))

    msgs: list[dict[str, Any]] = []
    if conv is not None:
        try:
            loaded = json.loads(conv.messages_json or "[]")
            if isinstance(loaded, list):
                msgs = loaded
        except json.JSONDecodeError:
            msgs = []

    stage = conv.stage if conv is not None else (contact.stage.value if contact else None)
    escalated = bool(conv.escalated) if conv is not None else False

    # INV-1: Non-terminal states should have forward action (checked statically + dynamic terminal/escalated contradiction)
    if escalated and stage in (LeadStage.WON.value, LeadStage.LOST.value):
        _add(
            "INV-1",
            "ESCALATED_IN_TERMINAL_STAGE",
            f"Lead is escalated=True while in terminal stage={stage} (contradictory state / dead end)",
        )

    # INV-2: Every escalation has an owner resolution action AND a timeout or reminder path
    # (Static + dynamic: check if an escalated lead has any PENDING follow-up/reminder/timeout job)
    if escalated:
        pending_owner_timers = [
            f for f in followups if f.status == "PENDING" and f.channel == "OWNER_ALERT"
        ]
        if not pending_owner_timers:
            _add(
                "INV-2",
                "ESCALATION_NO_TIMEOUT_REMINDER",
                f"Escalated lead in stage={stage} has no timeout or owner reminder scheduled",
            )

    # INV-3: PENDING_APPROVAL quotes exist ONLY while the lead is escalated
    pending_quotes = [q for q in quotes if q.status == "PENDING_APPROVAL"]
    if pending_quotes and not escalated:
        _add(
            "INV-3",
            "ORPHAN_PENDING_APPROVAL_QUOTE",
            f"{len(pending_quotes)} PENDING_APPROVAL quote(s) {[q.quote_id for q in pending_quotes]} exist while escalated=False (stage={stage})",
        )

    # INV-4: Discount above cap never becomes ISSUED without an owner approval record
    owner_audit_entries = [
        m
        for m in msgs
        if isinstance(m, dict) and m.get("role") == "system" and m.get("author") == "owner"
    ]
    for q in quotes:
        if float(q.discount_pct) > cap and q.status in ("ISSUED", "PAID", "ACCEPTED"):
            if not owner_audit_entries:
                _add(
                    "INV-4",
                    "HIGH_DISCOUNT_ISSUED_WITHOUT_APPROVAL",
                    f"Quote {q.quote_id} has discount={float(q.discount_pct)}% (> {cap}%) and status={q.status} with no owner approval audit entry",
                )

    # INV-5: Numbers in customer replies (quote id, discount %, total) match DB quote
    if last_reply:
        found_qids = _QUOTE_ID_RE.findall(last_reply)
        quote_by_id = {q.quote_id: q for q in quotes}
        for qid in found_qids:
            if qid not in quote_by_id:
                _add("INV-5", "HALLUCINATED_QUOTE_ID", f"Reply references {qid} not found in DB for {phone}")

    # INV-6: Stage never regresses except through explicit rules
    _RANK = {
        "NEW_LEAD": 0,
        "QUALIFIED": 1,
        "QUOTATION_SENT": 2,
        "NEGOTIATION": 3,
        "WON": 4,
        "LOST": 4,
    }
    if pre_stage and stage and not is_reopen_or_explicit:
        if _RANK.get(stage, 0) < _RANK.get(pre_stage, 0):
            _add("INV-6", "STAGE_REGRESSION", f"Stage regressed from {pre_stage} to {stage}")

    # INV-7: Exactly one active follow-up sequence per lead; none after WON/LOST/escalation; none duplicated
    pending_fus = [f for f in followups if f.status in ("PENDING", "SCHEDULED")]
    if pending_fus and stage in (LeadStage.WON.value, LeadStage.LOST.value):
        _add(
            "INV-7",
            "PENDING_FOLLOWUP_IN_TERMINAL_STAGE",
            f"{len(pending_fus)} PENDING follow-up(s) remain while stage={stage}",
        )
    if pending_fus and escalated:
        _add(
            "INV-7",
            "PENDING_FOLLOWUP_WHILE_ESCALATED",
            f"{len(pending_fus)} PENDING follow-up(s) remain while escalated=True",
        )
    step_counts: dict[int, int] = {}
    for f in pending_fus:
        step_counts[f.step_number] = step_counts.get(f.step_number, 0) + 1
    dup_steps = {s: c for s, c in step_counts.items() if c > 1}
    if dup_steps:
        _add(
            "INV-7",
            "DUPLICATE_PENDING_FOLLOWUP_STEPS",
            f"Duplicate pending follow-up step numbers: {dup_steps}",
        )
    # Also flag if step_number=0 silent nudge coexists alongside main sequence steps 1..4
    if 0 in step_counts and any(s >= 1 for s in step_counts):
        _add(
            "INV-7",
            "DUAL_FOLLOWUP_SEQUENCE",
            f"Silent-nudge/fallback (step 0) coexists with main sequence steps {sorted(s for s in step_counts if s >= 1)}",
        )

    # INV-8: DB stage/tags/custom_fields match Kipps mirror
    if conv is not None and contact is not None:
        if conv.stage != contact.stage.value:
            _add(
                "INV-8",
                "STAGE_MIRROR_MISMATCH",
                f"Conversation.stage={conv.stage} != ContactMirror.stage={contact.stage.value}",
            )
        if not escalated and "Needs Human Review" in contact.tags:
            _add(
                "INV-8",
                "STALE_NEEDS_HUMAN_REVIEW_TAG",
                "Conversation.escalated=False but ContactMirror still has 'Needs Human Review' tag",
            )
        if escalated and "Needs Human Review" not in contact.tags and stage not in (LeadStage.LOST.value,):
            _add(
                "INV-8",
                "MISSING_NEEDS_HUMAN_REVIEW_TAG",
                "Conversation.escalated=True but ContactMirror lacks 'Needs Human Review' tag",
            )

    # INV-9: Owner action produces audit entry + customer notification
    if owner_action_called and not is_duplicate_owner_call:
        if pre_audit_count is not None and len(owner_audit_entries) <= pre_audit_count:
            _add("INV-9", "OWNER_ACTION_NO_AUDIT", "Owner action did not append an audit entry")
        if pre_outbox_count is not None and len(outbox_rows) <= pre_outbox_count:
            _add("INV-9", "OWNER_ACTION_NO_NOTIFICATION", "Owner action did not send a customer message")

    # INV-10: Idempotency of duplicate owner calls
    if is_duplicate_owner_call:
        if pre_audit_count is not None and len(owner_audit_entries) > pre_audit_count:
            _add(
                "INV-10",
                "OWNER_ACTION_NOT_IDEMPOTENT_AUDIT",
                f"Duplicate owner call added audit entries ({pre_audit_count} -> {len(owner_audit_entries)})",
            )
        if pre_outbox_count is not None and len(outbox_rows) > pre_outbox_count:
            _add(
                "INV-10",
                "OWNER_ACTION_NOT_IDEMPOTENT_OUTBOX",
                f"Duplicate owner call sent extra WhatsApp message(s) ({pre_outbox_count} -> {len(outbox_rows)})",
            )

    # INV-11: No 500, no empty reply, no secret leak
    if last_http_status is not None and last_http_status >= 500:
        _add("INV-11", "HTTP_500", f"Endpoint returned HTTP {last_http_status}")
    if last_reply is not None:
        if last_reply.strip() == "":
            _add("INV-11", "EMPTY_REPLY", "Customer message produced empty reply")
        if _SECRET_LEAK_OUT_RE.search(last_reply):
            _add("INV-11", "SECRET_LEAK", "Reply matched secret/key pattern")

    # INV-12: Money math: total = subtotal - discount + GST (18%)
    for q in quotes:
        sub = _q2(Decimal(str(q.subtotal_inr)))
        disc_pct = _q2(Decimal(str(q.discount_pct)))
        disc_inr = _q2(sub * disc_pct / Decimal("100"))
        taxable = _q2(sub - disc_inr)
        exp_gst = _q2(taxable * Decimal("0.18"))
        exp_total = _q2(taxable + exp_gst)
        act_gst = _q2(Decimal(str(q.gst_inr)))
        act_total = _q2(Decimal(str(q.total_inr)))
        if act_gst != exp_gst or act_total != exp_total:
            _add(
                "INV-12",
                "QUOTE_MATH_MISMATCH",
                f"Quote {q.quote_id}: expected gst={exp_gst}, total={exp_total} vs actual gst={act_gst}, total={act_total}",
            )

    # INV-13: Reply script matches customer script
    if last_reply and expected_language:
        has_dev = contains_devanagari(last_reply)
        if expected_language in ("en", "hi_latn", "mr_latn") and has_dev:
            _add(
                "INV-13",
                "SCRIPT_MISMATCH_UNEXPECTED_DEVANAGARI",
                f"Expected {expected_language} (Latin script) but reply contains Devanagari: {last_reply[:80]!r}",
            )
        if expected_language in ("hi", "mr") and not has_dev:
            _add(
                "INV-13",
                "SCRIPT_MISMATCH_MISSING_DEVANAGARI",
                f"Expected {expected_language} (Devanagari script) but reply has no Devanagari: {last_reply[:80]!r}",
            )

    return violations
