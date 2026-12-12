"""Kipps.AI CRM, WhatsApp, and Voice adapter with mock/live modes and daily credit guardrail."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from typing import Any, Optional, Protocol, runtime_checkable
from uuid import uuid4

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.models import ContactMirror, KippsOutbox, KippsUsageLog
from app.db.session import normalize_phone
from app.models.schemas import ConversationSummary, KippsContact, LeadStage


class CreditLimitExceededError(RuntimeError):
    """Raised when live Kipps API calls reach the configured daily UTC limit."""


class KippsWebhookNotConfiguredError(ValueError, NotImplementedError):
    """Raised when a required live Kipps webhook URL is not configured."""


def get_today_live_call_count(db: Session) -> int:
    """Return the number of live Kipps API calls logged for the current UTC day."""
    day_start = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    day_end = day_start + timedelta(days=1)
    stmt = select(func.count(KippsUsageLog.id)).where(
        KippsUsageLog.mode == "live",
        KippsUsageLog.created_at >= day_start,
        KippsUsageLog.created_at < day_end,
    )
    return int(db.scalar(stmt) or 0)


@runtime_checkable
class KippsClient(Protocol):
    """Protocol implemented by MockKippsClient and LiveKippsClient."""

    def get_contact_by_phone(self, phone: str) -> Optional[KippsContact]: ...

    def upsert_contact(
        self, contact: KippsContact, sync_remote: bool = True
    ) -> KippsContact: ...

    def update_stage_and_tags(
        self,
        phone: str,
        stage: LeadStage,
        add_tags: list[str],
        custom_fields: dict[str, Any],
    ) -> KippsContact: ...

    def send_whatsapp_message(
        self,
        phone: str,
        text: str,
        template_name: Optional[str] = None,
        requires_template: bool = False,
    ) -> dict[str, Any]: ...

    def trigger_voice_call(
        self, phone: str, script_context: dict[str, Any]
    ) -> dict[str, Any]: ...

    def handoff_to_human(
        self, phone: str, summary: ConversationSummary
    ) -> dict[str, Any]: ...

    def verify_credentials(self) -> dict[str, Any]: ...


_MERGE_SCALAR_FIELDS = (
    "name",
    "city",
    "business",
    "budget_inr",
    "interested_product",
    "lead_score",
    "priority",
    "stage",
)


def _merge_and_persist_contact_mirror(
    db: Session, contact: KippsContact, id_prefix: str
) -> KippsContact:
    """Merge non-empty scalar fields, tags, and custom_fields into ContactMirror."""
    norm_phone = normalize_phone(contact.phone)
    row = db.get(ContactMirror, norm_phone)
    existing = (
        KippsContact.model_validate_json(row.data_json) if row is not None else None
    )

    resolved_id = (
        contact.contact_id
        or (existing.contact_id if existing else None)
        or f"{id_prefix}_{uuid4().hex[:12]}"
    )

    if existing is not None:
        merged_data = existing.model_dump()
        for field_name in _MERGE_SCALAR_FIELDS:
            if field_name in contact.model_fields_set:
                val = getattr(contact, field_name)
                if val is not None:
                    merged_data[field_name] = val
        merged_data["phone"] = norm_phone
        merged_data["contact_id"] = resolved_id
        merged_data["tags"] = list(dict.fromkeys([*existing.tags, *contact.tags]))
        merged_data["custom_fields"] = {
            **existing.custom_fields,
            **contact.custom_fields,
        }
        updated = KippsContact.model_validate(merged_data)
    else:
        updated = contact.model_copy(
            update={
                "phone": norm_phone,
                "contact_id": resolved_id,
                "tags": list(dict.fromkeys(contact.tags)),
                "custom_fields": dict(contact.custom_fields),
            }
        )

    payload_json = updated.model_dump_json()
    if row is None:
        db.add(
            ContactMirror(
                phone=norm_phone,
                kipps_contact_id=resolved_id,
                data_json=payload_json,
            )
        )
    else:
        row.kipps_contact_id = resolved_id
        row.data_json = payload_json

    return updated


def _update_mirror_stage_and_tags(
    db: Session,
    phone: str,
    stage: LeadStage,
    add_tags: list[str],
    custom_fields: dict[str, Any],
    id_prefix: str,
) -> KippsContact:
    """Update stage, deduplicated tags, and custom_fields in ContactMirror."""
    norm_phone = normalize_phone(phone)
    row = db.get(ContactMirror, norm_phone)
    if row is not None:
        existing = KippsContact.model_validate_json(row.data_json)
        resolved_id = existing.contact_id or f"{id_prefix}_{uuid4().hex[:12]}"
    else:
        resolved_id = f"{id_prefix}_{uuid4().hex[:12]}"
        existing = KippsContact(phone=norm_phone, contact_id=resolved_id)

    merged_tags = list(dict.fromkeys([*existing.tags, *add_tags]))
    merged_custom_fields = {**existing.custom_fields, **(custom_fields or {})}
    updated = existing.model_copy(
        update={
            "phone": norm_phone,
            "contact_id": resolved_id,
            "stage": stage,
            "tags": merged_tags,
            "custom_fields": merged_custom_fields,
        }
    )

    payload_json = updated.model_dump_json()
    if row is None:
        db.add(
            ContactMirror(
                phone=norm_phone,
                kipps_contact_id=resolved_id,
                data_json=payload_json,
            )
        )
    else:
        row.kipps_contact_id = resolved_id
        row.data_json = payload_json

    return updated


class MockKippsClient:
    """SQLite/Postgres-backed mock Kipps client using ContactMirror and an inspectable outbox."""

    def __init__(self, db: Session, settings: Optional[Settings] = None) -> None:
        self.db = db
        self.settings = settings or get_settings()
        self.outbox: list[dict[str, Any]] = []

    def _log_usage(self, action: str, phone: str) -> None:
        self.db.add(
            KippsUsageLog(
                mode="mock",
                action=action,
                phone=phone,
            )
        )

    def _record_outbox(self, channel: str, phone: str, entry: dict[str, Any]) -> None:
        self.outbox.append(entry)
        self.db.add(
            KippsOutbox(
                mode="mock",
                channel=channel,
                phone=phone,
                payload_json=json.dumps(entry, ensure_ascii=False),
            )
        )

    def get_contact_by_phone(self, phone: str) -> Optional[KippsContact]:
        norm_phone = normalize_phone(phone)
        row = self.db.get(ContactMirror, norm_phone)
        self._log_usage("get_contact_by_phone", norm_phone)
        self.db.commit()
        if row is None:
            return None
        return KippsContact.model_validate_json(row.data_json)

    def upsert_contact(
        self, contact: KippsContact, sync_remote: bool = True
    ) -> KippsContact:
        updated = _merge_and_persist_contact_mirror(self.db, contact, "mock_kipps")
        self._log_usage("upsert_contact", updated.phone)
        self.db.commit()
        return updated

    def update_stage_and_tags(
        self,
        phone: str,
        stage: LeadStage,
        add_tags: list[str],
        custom_fields: dict[str, Any],
    ) -> KippsContact:
        updated = _update_mirror_stage_and_tags(
            self.db, phone, stage, add_tags, custom_fields, "mock_kipps"
        )
        self._log_usage("update_stage_and_tags", updated.phone)
        self.db.commit()
        return updated

    def send_whatsapp_message(
        self,
        phone: str,
        text: str,
        template_name: Optional[str] = None,
        requires_template: bool = False,
    ) -> dict[str, Any]:
        norm_phone = normalize_phone(phone)
        entry: dict[str, Any] = {
            "channel": "whatsapp",
            "phone": norm_phone,
            "text": text,
            "requires_template": bool(requires_template),
            "template_name": template_name,
            "status": "mock_sent",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self._record_outbox("whatsapp", norm_phone, entry)
        self._log_usage("send_whatsapp_message", norm_phone)
        self.db.commit()
        return entry

    def trigger_voice_call(
        self, phone: str, script_context: dict[str, Any]
    ) -> dict[str, Any]:
        norm_phone = normalize_phone(phone)
        entry: dict[str, Any] = {
            "channel": "voice",
            "phone": norm_phone,
            "script_context": script_context,
            "voice_enabled": self.settings.KIPPS_VOICE_ENABLED,
            "status": "mock_triggered",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self._record_outbox("voice", norm_phone, entry)
        self._log_usage("trigger_voice_call", norm_phone)
        self.db.commit()
        return entry

    def handoff_to_human(
        self, phone: str, summary: ConversationSummary
    ) -> dict[str, Any]:
        norm_phone = normalize_phone(phone)
        entry: dict[str, Any] = {
            "channel": "human_handoff",
            "phone": norm_phone,
            "summary": summary.model_dump(mode="json"),
            "status": "mock_handed_off",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self._record_outbox("human_handoff", norm_phone, entry)
        self._log_usage("handoff_to_human", norm_phone)
        self.db.commit()
        return entry

    def verify_credentials(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "mode": "mock",
            "credits_consumed": 0,
        }


class LiveKippsClient:
    """Production Kipps client backed by Kipps.AI Webhook Triggers and daily credit caps."""

    def __init__(
        self,
        db: Session,
        settings: Optional[Settings] = None,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self.db = db
        self.settings = settings or get_settings()
        self._owns_http_client = http_client is None
        self.http_client = http_client or httpx.Client(timeout=10.0)

    def _enforce_credit_limit(self) -> None:
        count = get_today_live_call_count(self.db)
        if count >= self.settings.KIPPS_MAX_DAILY_LIVE_CALLS:
            raise CreditLimitExceededError(
                f"Daily live Kipps API call limit reached "
                f"({count}/{self.settings.KIPPS_MAX_DAILY_LIVE_CALLS})"
            )

    def _log_live_usage(self, action: str, phone: str) -> None:
        self.db.add(
            KippsUsageLog(
                mode="live",
                action=action,
                phone=phone,
            )
        )
        self.db.commit()

    @staticmethod
    def _build_flat_crm_payload(
        contact: KippsContact, event_type: str
    ) -> dict[str, Any]:
        return {
            "event_type": event_type,
            "phone": contact.phone,
            "name": contact.name,
            "city": contact.city,
            "business": contact.business,
            "budget_inr": contact.budget_inr,
            "interested_product": contact.interested_product,
            "lead_score": contact.lead_score,
            "priority": contact.priority.value,
            "lead_stage": contact.stage.value,
            "tags": list(contact.tags),
            "tags_csv": ", ".join(contact.tags),
            "custom_fields": dict(contact.custom_fields),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

    def _post_webhook(
        self,
        url: str,
        action: str,
        phone: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        norm_phone = normalize_phone(phone)
        self._enforce_credit_limit()

        target_url = (url or "").strip()
        if not target_url:
            raise KippsWebhookNotConfiguredError(
                f"Kipps webhook URL not configured for {action}"
            )

        headers = {
            "Authorization": f"Api-Key {self.settings.KIPPS_API_KEY}",
            "Content-Type": "application/json",
        }

        last_exc: Optional[Exception] = None
        resp: Optional[httpx.Response] = None

        for attempt in range(2):
            try:
                resp = self.http_client.post(
                    target_url, headers=headers, json=payload
                )
            except (httpx.TimeoutException, httpx.ConnectError) as exc:
                last_exc = exc
                if attempt == 0:
                    continue
                self._log_live_usage(action, norm_phone)
                raise

            if resp.status_code >= 500:
                if attempt == 0:
                    continue
                self._log_live_usage(action, norm_phone)
                resp.raise_for_status()

            if 400 <= resp.status_code < 500:
                self._log_live_usage(action, norm_phone)
                resp.raise_for_status()

            break

        if resp is None:
            self._log_live_usage(action, norm_phone)
            if last_exc is not None:
                raise last_exc
            raise RuntimeError(f"Kipps webhook call failed for {action}")

        self._log_live_usage(action, norm_phone)
        try:
            body: Any = resp.json()
        except ValueError:
            body = {"raw": resp.text}

        return {
            "status": "sent",
            "http_status": resp.status_code,
            "action": action,
            "response": body,
        }

    def get_contact_by_phone(self, phone: str) -> Optional[KippsContact]:
        norm_phone = normalize_phone(phone)
        row = self.db.get(ContactMirror, norm_phone)
        if row is None:
            return None
        return KippsContact.model_validate_json(row.data_json)

    def upsert_contact(
        self, contact: KippsContact, sync_remote: bool = True
    ) -> KippsContact:
        updated = _merge_and_persist_contact_mirror(self.db, contact, "kipps")
        self.db.commit()

        crm_url = (self.settings.KIPPS_CRM_SYNC_WEBHOOK_URL or "").strip()
        if sync_remote and crm_url:
            flat_payload = self._build_flat_crm_payload(
                updated, event_type="contact_sync"
            )
            self._post_webhook(crm_url, "contact_sync", updated.phone, flat_payload)

        return updated

    def update_stage_and_tags(
        self,
        phone: str,
        stage: LeadStage,
        add_tags: list[str],
        custom_fields: dict[str, Any],
    ) -> KippsContact:
        updated = _update_mirror_stage_and_tags(
            self.db, phone, stage, add_tags, custom_fields, "kipps"
        )
        self.db.commit()

        flat_payload = self._build_flat_crm_payload(updated, event_type="stage_update")
        self._post_webhook(
            self.settings.KIPPS_CRM_SYNC_WEBHOOK_URL,
            "crm_stage_sync",
            updated.phone,
            flat_payload,
        )
        return updated

    def send_whatsapp_message(
        self,
        phone: str,
        text: str,
        template_name: Optional[str] = None,
        requires_template: bool = False,
    ) -> dict[str, Any]:
        norm_phone = normalize_phone(phone)
        contact = self.get_contact_by_phone(norm_phone)
        payload = {
            "event_type": "whatsapp_message",
            "phone": norm_phone,
            "message": text,
            "requires_template": bool(requires_template),
            "template_name": template_name,
            "contact_name": contact.name if contact else None,
            "lead_stage": contact.stage.value if contact else LeadStage.NEW_LEAD.value,
        }
        return self._post_webhook(
            self.settings.KIPPS_FOLLOWUP_WEBHOOK_URL,
            "whatsapp_send",
            norm_phone,
            payload,
        )

    def trigger_voice_call(
        self, phone: str, script_context: dict[str, Any]
    ) -> dict[str, Any]:
        norm_phone = normalize_phone(phone)
        self._enforce_credit_limit()
        if not self.settings.KIPPS_VOICE_ENABLED:
            raise RuntimeError(
                "Voice calls are disabled (KIPPS_VOICE_ENABLED=false)"
            )
        payload = {
            "event_type": "voice_fallback",
            "phone": norm_phone,
            **(script_context or {}),
        }
        return self._post_webhook(
            self.settings.KIPPS_VOICE_WEBHOOK_URL,
            "voice_call",
            norm_phone,
            payload,
        )

    def handoff_to_human(
        self, phone: str, summary: ConversationSummary
    ) -> dict[str, Any]:
        norm_phone = normalize_phone(phone)
        target_url = (
            (self.settings.KIPPS_HANDOFF_WEBHOOK_URL or "").strip()
            or (self.settings.KIPPS_CRM_SYNC_WEBHOOK_URL or "").strip()
        )
        payload = {
            "event_type": "human_handoff",
            "phone": norm_phone,
            "escalated": True,
            "lead_stage": summary.current_stage.value,
            "lead_score": summary.lead_score,
            "intent": summary.intent.value,
            "budget_inr": summary.budget_inr,
            "next_best_action": summary.next_best_action,
            "owner_brief": summary.owner_brief,
            "actions_taken_csv": ", ".join(summary.actions_taken),
        }
        return self._post_webhook(target_url, "human_handoff", norm_phone, payload)

    def verify_credentials(self) -> dict[str, Any]:
        url = f"{self.settings.KIPPS_API_BASE_URL.rstrip('/')}/tenant/credential-test/"
        headers = {"Authorization": f"Api-Key {self.settings.KIPPS_API_KEY}"}
        resp = httpx.get(url, headers=headers, timeout=10.0)
        resp.raise_for_status()
        try:
            data: Any = resp.json()
        except ValueError:
            data = {"raw": resp.text}
        return {
            "status": "ok",
            "status_code": resp.status_code,
            "data": data,
        }


def get_kipps_client(
    db_session: Session,
    settings: Optional[Settings] = None,
    http_client: Optional[httpx.Client] = None,
) -> KippsClient:
    """Return MockKippsClient or LiveKippsClient based on KIPPS_MODE."""
    cfg = settings or get_settings()
    if cfg.KIPPS_MODE == "live":
        return LiveKippsClient(db_session, settings=cfg, http_client=http_client)
    return MockKippsClient(db_session, settings=cfg)
