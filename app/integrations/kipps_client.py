"""Kipps.AI CRM, WhatsApp, and Voice adapter with mock/live modes and daily credit guardrail."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Protocol, runtime_checkable
from uuid import uuid4

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.models import ContactMirror, KippsUsageLog
from app.db.session import normalize_phone
from app.models.schemas import ConversationSummary, KippsContact, LeadStage


class CreditLimitExceededError(RuntimeError):
    """Raised when live Kipps API calls reach the configured daily UTC limit."""


@runtime_checkable
class KippsClient(Protocol):
    """Protocol implemented by MockKippsClient and LiveKippsClient."""

    def get_contact_by_phone(self, phone: str) -> Optional[KippsContact]: ...

    def upsert_contact(self, contact: KippsContact) -> KippsContact: ...

    def update_stage_and_tags(
        self,
        phone: str,
        stage: LeadStage,
        add_tags: list[str],
        custom_fields: dict[str, Any],
    ) -> KippsContact: ...

    def send_whatsapp_message(self, phone: str, text: str) -> dict[str, Any]: ...

    def trigger_voice_call(
        self, phone: str, script_context: dict[str, Any]
    ) -> dict[str, Any]: ...

    def handoff_to_human(
        self, phone: str, summary: ConversationSummary
    ) -> dict[str, Any]: ...

    def verify_credentials(self) -> dict[str, Any]: ...


class MockKippsClient:
    """SQLite/Postgres-backed mock Kipps client using ContactMirror and an inspectable outbox."""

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

    def get_contact_by_phone(self, phone: str) -> Optional[KippsContact]:
        norm_phone = normalize_phone(phone)
        row = self.db.get(ContactMirror, norm_phone)
        self._log_usage("get_contact_by_phone", norm_phone)
        self.db.commit()
        if row is None:
            return None
        return KippsContact.model_validate_json(row.data_json)

    def upsert_contact(self, contact: KippsContact) -> KippsContact:
        norm_phone = normalize_phone(contact.phone)
        row = self.db.get(ContactMirror, norm_phone)
        existing = (
            KippsContact.model_validate_json(row.data_json)
            if row is not None
            else None
        )

        resolved_id = (
            contact.contact_id
            or (existing.contact_id if existing else None)
            or f"mock_kipps_{uuid4().hex[:12]}"
        )

        if existing is not None:
            merged_data = existing.model_dump()
            for field_name in self._MERGE_SCALAR_FIELDS:
                if field_name in contact.model_fields_set:
                    merged_data[field_name] = getattr(contact, field_name)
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
            self.db.add(
                ContactMirror(
                    phone=norm_phone,
                    kipps_contact_id=resolved_id,
                    data_json=payload_json,
                )
            )
        else:
            row.kipps_contact_id = resolved_id
            row.data_json = payload_json

        self._log_usage("upsert_contact", norm_phone)
        self.db.commit()
        return updated

    def update_stage_and_tags(
        self,
        phone: str,
        stage: LeadStage,
        add_tags: list[str],
        custom_fields: dict[str, Any],
    ) -> KippsContact:
        norm_phone = normalize_phone(phone)
        row = self.db.get(ContactMirror, norm_phone)
        if row is not None:
            existing = KippsContact.model_validate_json(row.data_json)
            resolved_id = existing.contact_id or f"mock_kipps_{uuid4().hex[:12]}"
        else:
            resolved_id = f"mock_kipps_{uuid4().hex[:12]}"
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
            self.db.add(
                ContactMirror(
                    phone=norm_phone,
                    kipps_contact_id=resolved_id,
                    data_json=payload_json,
                )
            )
        else:
            row.kipps_contact_id = resolved_id
            row.data_json = payload_json

        self._log_usage("update_stage_and_tags", norm_phone)
        self.db.commit()
        return updated

    def send_whatsapp_message(self, phone: str, text: str) -> dict[str, Any]:
        norm_phone = normalize_phone(phone)
        entry: dict[str, Any] = {
            "channel": "whatsapp",
            "phone": norm_phone,
            "text": text,
            "status": "mock_sent",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self.outbox.append(entry)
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
        self.outbox.append(entry)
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
        self.outbox.append(entry)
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
    """Live Kipps client enforcing daily UTC API credit caps before network calls."""

    def __init__(self, db: Session, settings: Optional[Settings] = None) -> None:
        self.db = db
        self.settings = settings or get_settings()

    def _enforce_credit_limit(self) -> None:
        day_start = datetime.now(timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        day_end = day_start + timedelta(days=1)

        stmt = select(func.count(KippsUsageLog.id)).where(
            KippsUsageLog.mode == "live",
            KippsUsageLog.created_at >= day_start,
            KippsUsageLog.created_at < day_end,
        )
        count = self.db.scalar(stmt) or 0
        if count >= self.settings.KIPPS_MAX_DAILY_LIVE_CALLS:
            raise CreditLimitExceededError(
                f"Daily live Kipps API call limit reached "
                f"({count}/{self.settings.KIPPS_MAX_DAILY_LIVE_CALLS})"
            )

    def get_contact_by_phone(self, phone: str) -> Optional[KippsContact]:
        self._enforce_credit_limit()
        raise NotImplementedError("Wire live Kipps endpoints in Phase 2")

    def upsert_contact(self, contact: KippsContact) -> KippsContact:
        self._enforce_credit_limit()
        raise NotImplementedError("Wire live Kipps endpoints in Phase 2")

    def update_stage_and_tags(
        self,
        phone: str,
        stage: LeadStage,
        add_tags: list[str],
        custom_fields: dict[str, Any],
    ) -> KippsContact:
        self._enforce_credit_limit()
        raise NotImplementedError("Wire live Kipps endpoints in Phase 2")

    def send_whatsapp_message(self, phone: str, text: str) -> dict[str, Any]:
        self._enforce_credit_limit()
        raise NotImplementedError("Wire live Kipps endpoints in Phase 2")

    def trigger_voice_call(
        self, phone: str, script_context: dict[str, Any]
    ) -> dict[str, Any]:
        self._enforce_credit_limit()
        if not self.settings.KIPPS_VOICE_ENABLED:
            raise RuntimeError(
                "Voice calls are disabled (KIPPS_VOICE_ENABLED=false)"
            )
        raise NotImplementedError("Wire live Kipps endpoints in Phase 2")

    def handoff_to_human(
        self, phone: str, summary: ConversationSummary
    ) -> dict[str, Any]:
        self._enforce_credit_limit()
        raise NotImplementedError("Wire live Kipps endpoints in Phase 2")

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
    db_session: Session, settings: Optional[Settings] = None
) -> KippsClient:
    """Return MockKippsClient or LiveKippsClient based on KIPPS_MODE."""
    cfg = settings or get_settings()
    if cfg.KIPPS_MODE == "live":
        return LiveKippsClient(db_session, settings=cfg)
    return MockKippsClient(db_session, settings=cfg)
