"""Kipps.AI CRM, WhatsApp, and Voice adapter with mock/live modes and daily credit guardrail."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import re
import time
from typing import Any, Optional, Protocol, runtime_checkable
from uuid import UUID, uuid4

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings, build_quotation_pdf_url, get_settings
from app.db.models import ContactMirror, Conversation, KippsOutbox, KippsUsageLog, Quotation
from app.db.session import normalize_phone
from app.models.schemas import ConversationSummary, KippsContact, LeadStage, Priority

logger = logging.getLogger(__name__)


ESCALATION_UPDATE_TEMPLATE_NAME = "opspilot_order_escalation_update"
ESCALATION_UPDATE_TEMPLATE_BODY = (
    "Hello {{1}}, here is an update on your request (Ref: {{2}}): {{3}}"
)


def sanitize_template_param(value: Any, fallback: str = "") -> str:
    """Normalize a WhatsApp template body variable to a clean single line (no newlines/tabs)."""
    if value is None:
        return fallback
    cleaned = re.sub(r"[\r\n\t]+", " ", str(value))
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned if cleaned else fallback


def render_escalation_template_text(
    customer_name: str,
    quote_id: str,
    status_summary: str,
) -> str:
    """Render the exact `opspilot_order_escalation_update` body text with sanitized variables."""
    p1 = sanitize_template_param(customer_name, fallback="Customer")
    p2 = sanitize_template_param(quote_id, fallback="N/A")
    p3 = sanitize_template_param(status_summary, fallback="Update available.")
    return (
        ESCALATION_UPDATE_TEMPLATE_BODY.replace("{{1}}", p1)
        .replace("{{2}}", p2)
        .replace("{{3}}", p3)
    )


_CAMPAIGN_WEBHOOK_UUID_RE = re.compile(
    r"/campaign/webhook/([0-9a-zA-Z_-]+)(?:/|$)",
    re.IGNORECASE,
)


def extract_campaign_uuid_from_webhook_url(url: str) -> Optional[str]:
    """Extract `{campaign_uuid}` from a Kipps campaign webhook URL."""
    cleaned = (url or "").strip()
    if not cleaned:
        return None
    match = _CAMPAIGN_WEBHOOK_UUID_RE.search(cleaned)
    return match.group(1) if match else None


def resolve_status_campaign_uuids(
    settings: Settings,
    explicit_uuids: Optional[list[str]] = None,
) -> list[str]:
    """Collect unique campaign UUIDs from explicit list, webhook URLs, and KIPPS_STATUS_CAMPAIGN_UUIDS."""
    if explicit_uuids is not None:
        return list(
            dict.fromkeys(str(u).strip() for u in explicit_uuids if str(u).strip())
        )
    found: list[str] = []
    for url in (
        settings.KIPPS_FOLLOWUP_WEBHOOK_URL,
        settings.KIPPS_HANDOFF_CAMPAIGN_WEBHOOK_URL,
    ):
        extracted = extract_campaign_uuid_from_webhook_url(url)
        if extracted:
            found.append(extracted)
    raw_extra = (settings.KIPPS_STATUS_CAMPAIGN_UUIDS or "").strip()
    if raw_extra:
        found.extend(part.strip() for part in raw_extra.split(",") if part.strip())
    return list(dict.fromkeys(found))


def _extract_campaign_response_ids(body: Any) -> dict[str, str]:
    """Defensively extract any lead/contact/campaign IDs from a campaign webhook JSON response."""
    ids: dict[str, str] = {}
    id_keys = ("uuid", "lead_id", "lead_uuid", "contact_id", "campaign_id", "campaign_uuid")

    def _scan(obj: Any) -> None:
        if isinstance(obj, dict):
            for k in id_keys:
                val = obj.get(k)
                if val is not None and str(val).strip() and k not in ids:
                    ids[k] = str(val).strip()
            for nested_key in ("data", "lead", "contact"):
                if isinstance(obj.get(nested_key), dict):
                    _scan(obj[nested_key])
            if isinstance(obj.get("results"), list) and obj["results"]:
                _scan(obj["results"][0])
        elif isinstance(obj, list) and obj:
            _scan(obj[0])

    _scan(body)
    return ids


def _backfill_contact_mirror_id(
    db: Session, norm_phone: str, candidate_id: Optional[str]
) -> None:
    """Backfill ContactMirror.kipps_contact_id if blank (or upgrade placeholder to UUID)."""
    clean_id = (candidate_id or "").strip()
    if not clean_id:
        return
    row = db.get(ContactMirror, norm_phone)
    if row is None:
        return
    current = (row.kipps_contact_id or "").strip()
    if not current or (not _is_valid_uuid(current) and _is_valid_uuid(clean_id)):
        row.kipps_contact_id = clean_id
        try:
            contact = KippsContact.model_validate_json(row.data_json)
            if not contact.contact_id or (
                not _is_valid_uuid(contact.contact_id) and _is_valid_uuid(clean_id)
            ):
                row.data_json = contact.model_copy(
                    update={"contact_id": clean_id}
                ).model_dump_json()
        except Exception:
            pass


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

    def get_contact_by_phone(
        self, phone: str, fetch_remote: bool = False, local_only: bool = False
    ) -> Optional[KippsContact]: ...

    def upsert_contact(
        self, contact: KippsContact, sync_remote: bool = True
    ) -> KippsContact: ...

    def update_stage_and_tags(
        self,
        phone: str,
        stage: LeadStage,
        add_tags: list[str],
        custom_fields: dict[str, Any],
        sync_remote: bool = True,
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
        self, phone: str, summary: ConversationSummary, sync_remote: bool = True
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

    def __init__(
        self,
        db: Session,
        settings: Optional[Settings] = None,
        mock_statuses: Optional[dict[str, list[dict[str, Any]]]] = None,
    ) -> None:
        self.db = db
        self.settings = settings or get_settings()
        self.outbox: list[dict[str, Any]] = []
        self.mock_statuses: dict[str, list[dict[str, Any]]] = dict(mock_statuses or {})
        self.last_status_error: Optional[str] = None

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

    def get_contact_by_phone(
        self, phone: str, fetch_remote: bool = False, local_only: bool = False
    ) -> Optional[KippsContact]:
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
        sync_remote: bool = True,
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
        self, phone: str, summary: ConversationSummary, sync_remote: bool = True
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

    def fetch_campaign_whatsapp_statuses(
        self, campaign_uuid: str
    ) -> list[dict[str, Any]]:
        self.last_status_error = None
        return list(self.mock_statuses.get(campaign_uuid, []))

    def fetch_contact_phone_by_uuid(self, contact_uuid: str) -> Optional[str]:
        return None


_PLACEHOLDER_PHONE_DIGITS = frozenset({"919876543210", "9876543210"})
_PLACEHOLDER_PHONE_STRINGS = frozenset(
    {
        "",
        "unknown",
        "none",
        "null",
        "n/a",
        "na",
        "placeholder",
        "string",
        "user",
        "anonymous",
    }
)
_PLACEHOLDER_NAMES = frozenset(
    {"", "unknown", "customer", "user", "anonymous", "none", "null", "n/a", "na"}
)


def _digits_only(value: Any) -> str:
    """Strip all non-digit characters from a phone string."""
    return re.sub(r"\D", "", str(value or ""))


def _phones_match(raw_a: Any, raw_b: Any) -> bool:
    """Return True if two phone strings match by exact digits or last 10 digits."""
    d_a = _digits_only(raw_a)
    d_b = _digits_only(raw_b)
    if not d_a or not d_b:
        return False
    if d_a == d_b:
        return True
    if len(d_a) >= 10 and len(d_b) >= 10:
        return d_a[-10:] == d_b[-10:]
    return False


def _search_phone_term(norm_phone: str) -> str:
    """Use last 10 digits for Kipps search so both `+91...` and `91...` contacts match."""
    digits = _digits_only(norm_phone)
    if len(digits) >= 10:
        return digits[-10:]
    return digits or norm_phone


def is_unresolved_phone(raw: Any) -> bool:
    """Return True if raw phone is blank, non-phone placeholder text, or a dummy sample number."""
    if not isinstance(raw, str):
        return True
    cleaned = raw.strip()
    if cleaned.lower() in _PLACEHOLDER_PHONE_STRINGS:
        return True
    digits = _digits_only(cleaned)
    if not digits:
        return True
    if digits in _PLACEHOLDER_PHONE_DIGITS:
        return True
    if len(digits) >= 10 and digits[-10:] == "9876543210":
        return True
    try:
        norm = normalize_phone(cleaned)
    except ValueError:
        return True
    return norm == "+919876543210"


def _is_placeholder_name(raw: Any) -> bool:
    if not isinstance(raw, str):
        return True
    return raw.strip().lower() in _PLACEHOLDER_NAMES


def _extract_remote_full_name(item: dict[str, Any]) -> Optional[str]:
    """Extract a clean full name from a Kipps contact or conversation dict."""
    for key in ("profile_name", "sender_name", "contact_name", "name"):
        val = item.get(key)
        if isinstance(val, str) and not _is_placeholder_name(val):
            return val.strip()
    first = str(item.get("first_name") or "").strip()
    last = str(item.get("last_name") or "").strip()
    combined = " ".join(p for p in (first, last) if p).strip()
    if combined and not _is_placeholder_name(combined):
        return combined
    contact_obj = item.get("contact")
    if isinstance(contact_obj, dict):
        return _extract_remote_full_name(contact_obj)
    return None


def _collect_conversation_texts(item: dict[str, Any]) -> list[str]:
    """Collect candidate message text snippets from a Kipps conversation record."""
    texts: list[str] = []
    for key in ("last_user_message", "last_message", "text", "body", "message", "content"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            texts.append(val.strip())
        elif isinstance(val, dict):
            for nested_key in ("text", "body", "content", "message"):
                nval = val.get(nested_key)
                if isinstance(nval, str) and nval.strip():
                    texts.append(nval.strip())
    messages = item.get("messages")
    if isinstance(messages, list):
        for msg in messages[-10:]:
            if isinstance(msg, dict):
                role = str(msg.get("role") or msg.get("sender") or msg.get("type") or "").lower()
                if role in ("assistant", "bot", "agent", "ai", "outbound"):
                    continue
                for mk in ("text", "body", "content", "message"):
                    mv = msg.get(mk)
                    if isinstance(mv, str) and mv.strip():
                        texts.append(mv.strip())
    return texts


def _extract_sort_timestamp(item: dict[str, Any]) -> str:
    """Return an ISO-like sortable timestamp string from a Kipps record, or empty string."""
    for key in (
        "last_user_message_at",
        "last_message_at",
        "updated_at",
        "timestamp",
        "created_at",
    ):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_items_list(body: Any) -> list[dict[str, Any]]:
    """Extract a list of dicts from paginated or wrapped Kipps API responses."""
    if isinstance(body, list):
        return [x for x in body if isinstance(x, dict)]
    if isinstance(body, dict):
        for key in ("results", "conversations", "data", "items"):
            val = body.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def _is_valid_uuid(value: Optional[str]) -> bool:
    """Return True if value is a valid UUID string."""
    if not value:
        return False
    try:
        UUID(str(value).strip())
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def _split_name(full_name: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Split a display name into (first_name, last_name) for Kipps Contact payloads."""
    cleaned = (full_name or "").strip()
    if not cleaned:
        return None, None
    parts = cleaned.split(None, 1)
    first_name = parts[0]
    last_name = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
    return first_name, last_name


def _extract_tag_names(raw_tags: Any) -> list[str]:
    """Normalize Kipps Tag objects ({id, name}) or string lists into deduplicated tag names."""
    if not isinstance(raw_tags, list):
        return []
    names: list[str] = []
    for item in raw_tags:
        if isinstance(item, dict):
            val = str(item.get("name") or "").strip()
        elif isinstance(item, str):
            val = item.strip()
        else:
            val = ""
        if val:
            names.append(val)
    return list(dict.fromkeys(names))


def _parse_remote_contact(remote: dict[str, Any], fallback_phone: str) -> KippsContact:
    """Map a Kipps OpenAPI Contact JSON object into OpsPilot's KippsContact schema."""
    raw_phone = remote.get("phone_number") or fallback_phone
    norm_phone = normalize_phone(str(raw_phone))

    first_name = str(remote.get("first_name") or "").strip()
    last_name = str(remote.get("last_name") or "").strip()
    full_name = " ".join(p for p in (first_name, last_name) if p) or None

    raw_cf = remote.get("custom_fields")
    cf = dict(raw_cf) if isinstance(raw_cf, dict) else {}

    stage = LeadStage.NEW_LEAD
    raw_stage = cf.get("lead_stage")
    if raw_stage:
        try:
            stage = LeadStage(str(raw_stage).strip().upper())
        except ValueError:
            stage = LeadStage.NEW_LEAD

    lead_score = 0
    raw_score = cf.get("lead_score")
    if raw_score is not None and raw_score != "":
        try:
            lead_score = max(0, min(100, int(float(raw_score))))
        except (ValueError, TypeError):
            lead_score = 0

    priority = Priority.MEDIUM
    raw_priority = cf.get("priority")
    if raw_priority:
        try:
            priority = Priority(str(raw_priority).strip().upper())
        except ValueError:
            priority = Priority.MEDIUM

    budget_inr: Optional[int] = None
    raw_budget = cf.get("budget_inr")
    if raw_budget is not None and raw_budget != "":
        try:
            budget_inr = int(float(raw_budget))
        except (ValueError, TypeError):
            budget_inr = None

    interested_product = str(cf.get("interested_product") or "").strip() or None
    city = str(cf.get("city") or "").strip() or None
    business = str(cf.get("business_name") or cf.get("business") or "").strip() or None

    contact_id = str(remote["id"]).strip() if remote.get("id") else None
    return KippsContact(
        contact_id=contact_id,
        phone=norm_phone,
        name=full_name,
        city=city,
        business=business,
        budget_inr=budget_inr,
        interested_product=interested_product,
        lead_score=lead_score,
        priority=priority,
        stage=stage,
        tags=_extract_tag_names(remote.get("tags")),
        custom_fields=cf,
    )


_DEFAULT_HTTP_TIMEOUT_SECONDS = 3.0
_HOT_PATH_FALLBACK_TIMEOUT_SECONDS = 4.0
_FALLBACK_TOTAL_BUDGET_SECONDS = 4.5


class LiveKippsClient:
    """Production Kipps client backed by Kipps v1 REST APIs, Workflow Webhooks, and daily credit caps."""

    def __init__(
        self,
        db: Session,
        settings: Optional[Settings] = None,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self.db = db
        self.settings = settings or get_settings()
        self._owns_http_client = http_client is None
        self.http_client = http_client or httpx.Client(
            timeout=_DEFAULT_HTTP_TIMEOUT_SECONDS
        )
        self._remote_checked_phones: set[str] = set()
        self._remote_phone_formats: dict[str, str] = {}
        self.last_status_error: Optional[str] = None

    @property
    def base_url(self) -> str:
        return self.settings.KIPPS_API_BASE_URL.rstrip("/")

    @property
    def api_key(self) -> str:
        return self.settings.KIPPS_API_KEY

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Api-Key {self.api_key}",
            "Content-Type": "application/json",
        }

    def _http_get(
        self,
        url: str,
        params: Optional[dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> httpx.Response:
        headers = self._auth_headers()
        eff_timeout = (
            float(timeout) if timeout is not None else _DEFAULT_HTTP_TIMEOUT_SECONDS
        )
        kwargs: dict[str, Any] = {"headers": headers, "timeout": eff_timeout}
        if params is not None:
            kwargs["params"] = params
        if not self._owns_http_client:
            return self.http_client.get(url, **kwargs)
        return httpx.get(url, **kwargs)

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

    def _get_local_contact(self, norm_phone: str) -> Optional[KippsContact]:
        row = self.db.get(ContactMirror, norm_phone)
        if row is None:
            return None
        return KippsContact.model_validate_json(row.data_json)

    def _get_latest_summary_fields(self, norm_phone: str) -> tuple[str, str]:
        """Return (next_best_action, owner_brief) from latest Conversation summary, or ('', '')."""
        conv = self.db.scalar(
            select(Conversation)
            .where(Conversation.phone == norm_phone)
            .order_by(Conversation.updated_at.desc())
        )
        if conv is None or not conv.summary_json:
            return "", ""
        try:
            data = json.loads(conv.summary_json)
        except json.JSONDecodeError:
            return "", ""
        if not isinstance(data, dict):
            return "", ""
        return (
            str(data.get("next_best_action") or "").strip(),
            str(data.get("owner_brief") or "").strip(),
        )

    def _get_latest_quote_campaign_fields(self, norm_phone: str) -> dict[str, str]:
        """Return flat string quote metadata from the latest Quotation for campaign webhooks."""
        quote = self.db.scalar(
            select(Quotation)
            .where(Quotation.phone == norm_phone)
            .order_by(Quotation.created_at.desc())
        )
        if quote is None:
            return {
                "quote_id": "",
                "product_summary": "",
                "grand_total_inr": "",
                "pdf_url": "",
                "status_summary": "",
            }
        product_summary = ""
        try:
            items = json.loads(quote.items_json or "[]")
            if isinstance(items, list) and items and isinstance(items[0], dict):
                first_item = items[0]
                pname = str(first_item.get("name") or first_item.get("sku") or "").strip()
                qty = first_item.get("quantity")
                product_summary = f"{pname} (x{qty})" if pname and qty else pname
        except json.JSONDecodeError:
            product_summary = ""
        total_str = f"{float(quote.total_inr):,.2f}".rstrip("0").rstrip(".")
        return {
            "quote_id": str(quote.quote_id or ""),
            "product_summary": product_summary,
            "grand_total_inr": total_str,
            "pdf_url": build_quotation_pdf_url(quote.quote_id, self.settings),
            "status_summary": f"Quote {quote.quote_id} ({quote.status}), total INR {total_str}",
        }

    @staticmethod
    def _clean_campaign_str(value: Any, fallback: str = "") -> str:
        if value is None:
            return fallback
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned if cleaned else fallback
        return str(value)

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

    @staticmethod
    def _build_campaign_contact_payload(
        norm_phone: str,
        contact: Optional[KippsContact],
        **extra: Any,
    ) -> dict[str, Any]:
        raw_name = (
            extra.get("first_name")
            or extra.get("customer_name")
            or (contact.name if contact else None)
            or ""
        )
        customer_name = str(raw_name).strip() or "Customer"
        _, last_name = _split_name(contact.name if contact else None)
        cf = dict(contact.custom_fields) if contact else {}

        quote_id = LiveKippsClient._clean_campaign_str(extra.get("quote_id"))
        if not quote_id:
            quote_id = LiveKippsClient._clean_campaign_str(cf.get("last_quote_id"))

        product_summary = LiveKippsClient._clean_campaign_str(extra.get("product_summary"))
        if not product_summary and contact and contact.interested_product:
            product_summary = LiveKippsClient._clean_campaign_str(contact.interested_product)

        grand_total_raw = extra.get("grand_total_inr")
        if grand_total_raw is None:
            grand_total_raw = cf.get("last_quote_total_inr")
        grand_total_inr = LiveKippsClient._clean_campaign_str(grand_total_raw)

        pdf_url = LiveKippsClient._clean_campaign_str(extra.get("pdf_url"))
        template_name = LiveKippsClient._clean_campaign_str(extra.get("template_name"))
        status_summary = LiveKippsClient._clean_campaign_str(extra.get("status_summary"))
        message_val = LiveKippsClient._clean_campaign_str(extra.get("message"))
        owner_brief = LiveKippsClient._clean_campaign_str(
            extra.get("owner_brief") or cf.get("owner_brief")
        )
        next_best_action = LiveKippsClient._clean_campaign_str(
            extra.get("next_best_action") or cf.get("next_best_action")
        )
        interested_product = LiveKippsClient._clean_campaign_str(
            contact.interested_product if contact else None
        )
        budget_val = contact.budget_inr if (contact and contact.budget_inr is not None) else ""

        payload: dict[str, Any] = {
            "phone": norm_phone,
            "phone_number": norm_phone,
            "first_name": customer_name,
            "last_name": LiveKippsClient._clean_campaign_str(last_name),
            "name": customer_name,
            "quote_id": quote_id,
            "status_summary": status_summary,
            "product_summary": product_summary,
            "grand_total_inr": grand_total_inr,
            "pdf_url": pdf_url,
            "message": message_val,
            "template_name": template_name,
            "requires_template": bool(extra.get("requires_template", False)),
            "lead_stage": contact.stage.value if contact else LeadStage.NEW_LEAD.value,
            "lead_score": contact.lead_score if contact else 0,
            "budget_inr": budget_val,
            "interested_product": interested_product,
            "owner_brief": owner_brief,
            "next_best_action": next_best_action,
            "tags": list(contact.tags) if contact else [],
        }
        for key, value in extra.items():
            if value is None:
                if key not in payload:
                    payload[key] = ""
                continue
            payload[key] = value
        # Ensure flat top-level keys remain non-None strings
        for str_key in (
            "phone",
            "first_name",
            "quote_id",
            "status_summary",
            "product_summary",
            "grand_total_inr",
            "pdf_url",
            "template_name",
            "owner_brief",
            "next_best_action",
            "message",
            "last_name",
            "name",
            "interested_product",
        ):
            if payload.get(str_key) is None:
                payload[str_key] = ""
            elif str_key == "first_name" and not str(payload[str_key]).strip():
                payload[str_key] = "Customer"
        for k, v in list(payload.items()):
            if v is None:
                payload[k] = ""
        return payload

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

        headers = self._auth_headers()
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

    def _request_with_retry(
        self,
        method: str,
        url: str,
        payload: dict[str, Any],
    ) -> httpx.Response:
        headers = self._auth_headers()
        last_exc: Optional[Exception] = None
        resp: Optional[httpx.Response] = None

        for attempt in range(2):
            try:
                resp = self.http_client.request(
                    method, url, headers=headers, json=payload
                )
            except (httpx.TimeoutException, httpx.ConnectError) as exc:
                last_exc = exc
                if attempt == 0:
                    continue
                raise

            if resp.status_code >= 500 and attempt == 0:
                continue
            return resp

        if last_exc is not None:
            raise last_exc
        assert resp is not None
        return resp

    def _find_remote_contact_raw(
        self, norm_phone: str, page_size: int = 10
    ) -> Optional[dict[str, Any]]:
        url = f"{self.base_url}/api/v1/contacts/contacts/"
        search_term = _search_phone_term(norm_phone)
        resp = self._http_get(
            url,
            params={"search": search_term, "page_size": page_size},
        )
        self._remote_checked_phones.add(norm_phone)
        resp.raise_for_status()
        results = _extract_items_list(resp.json())

        for item in results:
            raw_item_phone = str(item.get("phone_number") or "").strip()
            if not raw_item_phone:
                continue
            if _phones_match(raw_item_phone, norm_phone):
                self._remote_phone_formats[norm_phone] = raw_item_phone
                return item
        return None

    def resolve_recent_whatsapp_caller(
        self,
        text: Optional[str] = None,
        timeout: float = _HOT_PATH_FALLBACK_TIMEOUT_SECONDS,
    ) -> Optional[tuple[str, Optional[str]]]:
        """Resolve the real WhatsApp caller (phone, name) via read-only Kipps APIs.

        Caps per-call timeout at <= 4.0s and total hot-path budget at <= 4.5s.
        On a read/connect timeout from the primary endpoint, returns None immediately
        instead of chaining a second blocking timeout.
        """
        target_text = (text or "").strip().lower()
        per_call_cap = min(float(timeout), _HOT_PATH_FALLBACK_TIMEOUT_SECONDS)
        deadline = time.monotonic() + _FALLBACK_TOTAL_BUDGET_SECONDS

        # 1. Try WhatsApp conversations endpoint first (matches message text when present)
        conv_url = f"{self.base_url}/integrations/whatsapp-conversation-by-number/"
        primary_timeout = min(per_call_cap, max(0.1, deadline - time.monotonic()))
        try:
            resp = self._http_get(
                conv_url,
                params={"has_user_replied": True, "page": 1, "page_size": 20},
                timeout=primary_timeout,
            )
            resp.raise_for_status()
            items = _extract_items_list(resp.json())
            candidates: list[tuple[bool, str, str, Optional[str]]] = []
            for item in items:
                contact_obj = item.get("contact") if isinstance(item.get("contact"), dict) else {}
                raw_phone = None
                for candidate_val in (
                    item.get("phone_number"),
                    item.get("phone"),
                    item.get("from"),
                    item.get("user_phone"),
                    item.get("whatsapp_number"),
                    item.get("wa_id"),
                    contact_obj.get("phone_number"),
                    contact_obj.get("phone"),
                ):
                    if isinstance(candidate_val, str) and not is_unresolved_phone(candidate_val):
                        raw_phone = candidate_val.strip()
                        break
                if not raw_phone:
                    continue
                norm_phone = normalize_phone(raw_phone)
                name = _extract_remote_full_name(item)
                ts = _extract_sort_timestamp(item)
                text_match = False
                if target_text:
                    for snippet in _collect_conversation_texts(item):
                        sl = snippet.lower()
                        if target_text == sl or target_text in sl or sl in target_text:
                            text_match = True
                            break
                candidates.append((text_match, ts, norm_phone, name))

            if candidates:
                candidates.sort(key=lambda row: (row[0], row[1]), reverse=True)
                _, _, best_phone, best_name = candidates[0]
                return best_phone, best_name
        except httpx.TimeoutException as exc:
            logger.warning(
                "Kipps whatsapp-conversation-by-number fallback timed out (cap=%.1fs): %s",
                primary_timeout,
                exc,
            )
            return None
        except Exception as exc:
            logger.warning(
                "Kipps whatsapp-conversation-by-number fallback failed: %s", exc
            )

        remaining = deadline - time.monotonic()
        if remaining <= 0.2:
            logger.warning(
                "Skipping Kipps contacts list caller fallback (budget exhausted, remaining=%.2fs)",
                remaining,
            )
            return None

        # 2. Secondary fallback only if primary failed fast (e.g., HTTP 500) within budget
        contacts_url = f"{self.base_url}/api/v1/contacts/contacts/"
        secondary_timeout = min(per_call_cap, remaining)
        try:
            resp = self._http_get(
                contacts_url,
                params={"page_size": 20},
                timeout=secondary_timeout,
            )
            resp.raise_for_status()
            items = _extract_items_list(resp.json())
            contact_candidates: list[tuple[bool, str, str, Optional[str], str]] = []
            for item in items:
                raw_phone = item.get("phone_number")
                if not isinstance(raw_phone, str) or is_unresolved_phone(raw_phone):
                    continue
                raw_clean = raw_phone.strip()
                norm_phone = normalize_phone(raw_clean)
                is_wa = str(item.get("source") or "").strip().upper() == "WHATSAPP"
                ts = _extract_sort_timestamp(item)
                name = _extract_remote_full_name(item)
                contact_candidates.append((is_wa, ts, norm_phone, name, raw_clean))

            if contact_candidates:
                contact_candidates.sort(key=lambda row: (row[0], row[1]), reverse=True)
                _, _, best_phone, best_name, raw_clean = contact_candidates[0]
                self._remote_phone_formats[best_phone] = raw_clean
                return best_phone, best_name
        except Exception as exc:
            logger.warning("Kipps contacts list caller fallback failed: %s", exc)

        return None

    def get_contact_by_phone(
        self, phone: str, fetch_remote: bool = False, local_only: bool = False
    ) -> Optional[KippsContact]:
        norm_phone = normalize_phone(phone)
        local_contact = self._get_local_contact(norm_phone)
        if local_only or (local_contact is not None and not fetch_remote):
            return local_contact

        try:
            remote = self._find_remote_contact_raw(norm_phone, page_size=10)
            if remote is None:
                return local_contact
            parsed = _parse_remote_contact(remote, norm_phone)
            persisted = _merge_and_persist_contact_mirror(self.db, parsed, "kipps")
            self.db.commit()
            return persisted
        except Exception as exc:
            logger.warning(
                "Kipps remote contact read failed for %s: %s", norm_phone, exc
            )
            return local_contact

    def _build_contact_rest_payload(
        self,
        contact: KippsContact,
        assignee: Optional[str] = None,
        phone_number_override: Optional[str] = None,
    ) -> dict[str, Any]:
        norm_phone = normalize_phone(contact.phone)
        first_name, last_name = _split_name(contact.name)
        dedup_tags = list(
            dict.fromkeys(
                t.strip() for t in contact.tags if isinstance(t, str) and t.strip()
            )
        )
        cf: dict[str, Any] = dict(contact.custom_fields or {})
        language_val = (
            str(cf.get("language") or cf.get("last_language") or "en").strip().lower()
            or "en"
        )
        nba_val = str(cf.get("next_best_action") or "").strip()
        brief_val = str(cf.get("owner_brief") or "").strip()
        if not nba_val or not brief_val:
            conv_nba, conv_brief = self._get_latest_summary_fields(norm_phone)
            if not nba_val and conv_nba:
                nba_val = conv_nba
            if not brief_val and conv_brief:
                brief_val = conv_brief
        cf.update(
            {
                "lead_stage": contact.stage.value,
                "lead_score": contact.lead_score,
                "priority": contact.priority.value,
                "budget_inr": contact.budget_inr,
                "interested_product": contact.interested_product,
                "city": contact.city,
                "business_name": contact.business,
                "language": language_val,
                "next_best_action": nba_val,
                "owner_brief": brief_val,
            }
        )
        payload: dict[str, Any] = {
            "phone_number": (phone_number_override or "").strip() or norm_phone,
            "first_name": first_name,
            "last_name": last_name,
            "tags": dedup_tags,
            "source": "WHATSAPP",
            "custom_fields": cf,
        }
        assignee_clean = (assignee or "").strip()
        if assignee_clean:
            payload["assignee"] = assignee_clean
        return payload

    def _sync_contact_rest(
        self, contact: KippsContact, assignee: Optional[str] = None
    ) -> KippsContact:
        norm_phone = normalize_phone(contact.phone)
        self._enforce_credit_limit()

        remote_uuid: Optional[str] = None
        if _is_valid_uuid(contact.contact_id):
            remote_uuid = str(contact.contact_id).strip()
        else:
            row = self.db.get(ContactMirror, norm_phone)
            if row is not None and _is_valid_uuid(row.kipps_contact_id):
                remote_uuid = str(row.kipps_contact_id).strip()

        if remote_uuid is None and norm_phone not in self._remote_checked_phones:
            try:
                found = self._find_remote_contact_raw(norm_phone, page_size=5)
                if found and _is_valid_uuid(found.get("id")):
                    remote_uuid = str(found["id"]).strip()
                    remote_name = _extract_remote_full_name(found)
                    if remote_name and _is_placeholder_name(contact.name):
                        contact = contact.model_copy(update={"name": remote_name})
            except Exception as exc:
                logger.warning(
                    "Kipps pre-sync lookup failed for %s: %s", norm_phone, exc
                )

        phone_override = self._remote_phone_formats.get(norm_phone)
        payload = self._build_contact_rest_payload(
            contact, assignee=assignee, phone_number_override=phone_override
        )
        contacts_base = f"{self.base_url}/api/v1/contacts/contacts"

        try:
            if remote_uuid is not None:
                resp = self._request_with_retry(
                    "PATCH", f"{contacts_base}/{remote_uuid}/", payload
                )
            else:
                resp = self._request_with_retry("POST", f"{contacts_base}/", payload)
                if resp.status_code in (400, 409):
                    try:
                        found = self._find_remote_contact_raw(norm_phone, page_size=5)
                    except Exception:
                        found = None
                    if found and _is_valid_uuid(found.get("id")):
                        remote_uuid = str(found["id"]).strip()
                        remote_name = _extract_remote_full_name(found)
                        if remote_name and _is_placeholder_name(contact.name):
                            contact = contact.model_copy(update={"name": remote_name})
                        phone_override = self._remote_phone_formats.get(norm_phone)
                        payload = self._build_contact_rest_payload(
                            contact,
                            assignee=assignee,
                            phone_number_override=phone_override,
                        )
                        resp = self._request_with_retry(
                            "PATCH", f"{contacts_base}/{remote_uuid}/", payload
                        )
        except (httpx.TimeoutException, httpx.ConnectError):
            self._log_live_usage("contact_sync_rest", norm_phone)
            raise

        if resp.status_code >= 400:
            self._log_live_usage("contact_sync_rest", norm_phone)
            resp.raise_for_status()

        try:
            body = resp.json()
        except ValueError:
            body = {}

        returned_id = (
            str(body["id"]).strip()
            if isinstance(body, dict) and body.get("id")
            else remote_uuid
        )
        to_persist = contact.model_copy(
            update={"contact_id": returned_id or contact.contact_id}
        )
        persisted = _merge_and_persist_contact_mirror(self.db, to_persist, "kipps")
        self._log_live_usage("contact_sync_rest", norm_phone)
        return persisted

    def upsert_contact(
        self, contact: KippsContact, sync_remote: bool = True
    ) -> KippsContact:
        updated = _merge_and_persist_contact_mirror(self.db, contact, "kipps")
        self.db.commit()

        if not sync_remote:
            return updated

        updated = self._sync_contact_rest(updated)
        crm_url = (self.settings.KIPPS_CRM_SYNC_WEBHOOK_URL or "").strip()
        if crm_url:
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
        sync_remote: bool = True,
    ) -> KippsContact:
        updated = _update_mirror_stage_and_tags(
            self.db, phone, stage, add_tags, custom_fields, "kipps"
        )
        self.db.commit()

        if not sync_remote:
            return updated

        updated = self._sync_contact_rest(updated)
        crm_url = (self.settings.KIPPS_CRM_SYNC_WEBHOOK_URL or "").strip()
        if crm_url:
            flat_payload = self._build_flat_crm_payload(
                updated, event_type="stage_update"
            )
            self._post_webhook(
                crm_url,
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
        *,
        quote_id: Optional[str] = None,
        status_summary: Optional[str] = None,
        product_summary: Optional[str] = None,
        grand_total_inr: Optional[Any] = None,
        pdf_url: Optional[str] = None,
        first_name: Optional[str] = None,
    ) -> dict[str, Any]:
        norm_phone = normalize_phone(phone)
        contact = self._get_local_contact(norm_phone)
        quote_meta = self._get_latest_quote_campaign_fields(norm_phone)
        resolved_status = (
            status_summary
            if status_summary is not None
            else (quote_meta["status_summary"] or text[:240])
        )
        payload = self._build_campaign_contact_payload(
            norm_phone,
            contact,
            event_type="whatsapp_message",
            first_name=first_name,
            message=text,
            requires_template=bool(requires_template),
            template_name=template_name or "",
            quote_id=quote_id if quote_id is not None else quote_meta["quote_id"],
            status_summary=resolved_status,
            product_summary=(
                product_summary
                if product_summary is not None
                else (quote_meta["product_summary"] or (contact.interested_product if contact else ""))
            ),
            grand_total_inr=(
                grand_total_inr
                if grand_total_inr is not None
                else quote_meta["grand_total_inr"]
            ),
            pdf_url=pdf_url if pdf_url is not None else quote_meta["pdf_url"],
            contact_name=(contact.name if contact and contact.name else "Customer"),
        )
        res = self._post_webhook(
            self.settings.KIPPS_FOLLOWUP_WEBHOOK_URL,
            "whatsapp_send",
            norm_phone,
            payload,
        )
        response_ids = _extract_campaign_response_ids(res.get("response"))
        campaign_uuid = extract_campaign_uuid_from_webhook_url(
            self.settings.KIPPS_FOLLOWUP_WEBHOOK_URL
        )
        outbox_entry: dict[str, Any] = {
            "channel": "whatsapp",
            "phone": norm_phone,
            "text": text,
            "requires_template": bool(requires_template),
            "template_name": template_name or "",
            "status": "SENT",
            "delivery_status": "SENT",
            "http_status": res.get("http_status"),
            "campaign_uuid": campaign_uuid or response_ids.get("campaign_uuid") or "",
            "response_ids": response_ids,
            **response_ids,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self.db.add(
            KippsOutbox(
                mode="live",
                channel="whatsapp",
                phone=norm_phone,
                payload_json=json.dumps(outbox_entry, ensure_ascii=False),
            )
        )
        backfill_id = (
            response_ids.get("contact_id")
            or response_ids.get("uuid")
            or response_ids.get("lead_id")
            or response_ids.get("lead_uuid")
        )
        _backfill_contact_mirror_id(self.db, norm_phone, backfill_id)
        self.db.commit()
        return res

    def send_handoff_campaign_update(
        self,
        phone: str,
        text: str,
        template_name: str = "opspilot_order_escalation_update",
        template_params: Optional[list[str]] = None,
        *,
        quote_id: Optional[str] = None,
        status_summary: Optional[str] = None,
        product_summary: Optional[str] = None,
        grand_total_inr: Optional[Any] = None,
        pdf_url: Optional[str] = None,
        first_name: Optional[str] = None,
    ) -> dict[str, Any]:
        """Dispatch an owner approval/escalation update via KIPPS_HANDOFF_CAMPAIGN_WEBHOOK_URL.

        Kipps OpenAPI v1 has no general outbound WhatsApp send endpoint or manual_reply toggle,
        so campaign webhook triggers are the only general outbound mechanism. Includes flat
        top-level keys because Kipps webhook mapping does not support array indexing like
        `template_params.0`. When unconfigured, records a SKIPPED entry in KippsOutbox without raising.
        """
        norm_phone = normalize_phone(phone)
        params = [sanitize_template_param(p) for p in (template_params or [])]
        campaign_url = (self.settings.KIPPS_HANDOFF_CAMPAIGN_WEBHOOK_URL or "").strip()

        if not campaign_url:
            reason = "KIPPS_HANDOFF_CAMPAIGN_WEBHOOK_URL not configured"
            entry: dict[str, Any] = {
                "channel": "whatsapp",
                "phone": norm_phone,
                "text": text,
                "requires_template": True,
                "template_name": template_name,
                "template_params": params,
                "status": "SKIPPED",
                "reason": reason,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            self.db.add(
                KippsOutbox(
                    mode="live",
                    channel="whatsapp",
                    phone=norm_phone,
                    payload_json=json.dumps(entry, ensure_ascii=False),
                )
            )
            self.db.commit()
            return entry

        contact = self._get_local_contact(norm_phone)
        quote_meta = self._get_latest_quote_campaign_fields(norm_phone)
        resolved_first_name = sanitize_template_param(
            first_name
            or (params[0] if len(params) >= 1 and params[0] else None)
            or (contact.name if contact and contact.name else None)
            or "Customer",
            fallback="Customer",
        )
        resolved_quote_id = sanitize_template_param(
            quote_id
            if quote_id is not None
            else (
                params[1]
                if len(params) >= 2 and params[1] and params[1] != "N/A"
                else quote_meta["quote_id"]
            )
        )
        resolved_pdf_url = sanitize_template_param(
            pdf_url if pdf_url is not None else quote_meta["pdf_url"]
        )
        default_status = quote_meta["status_summary"] or text[:240]
        if resolved_pdf_url and resolved_pdf_url not in default_status:
            default_status = (
                f"{default_status}. PDF: {resolved_pdf_url} — reply YES to confirm."
            )
        resolved_status_summary = sanitize_template_param(
            status_summary
            if status_summary is not None
            else (params[2] if len(params) >= 3 and params[2] else default_status)
        )
        rendered_text = (
            render_escalation_template_text(
                resolved_first_name,
                resolved_quote_id or "N/A",
                resolved_status_summary,
            )
            if template_name == ESCALATION_UPDATE_TEMPLATE_NAME
            else text
        )
        if template_name == ESCALATION_UPDATE_TEMPLATE_NAME:
            params = [
                resolved_first_name,
                resolved_quote_id or "N/A",
                resolved_status_summary,
            ]
        payload = self._build_campaign_contact_payload(
            norm_phone,
            contact,
            event_type="handoff_approval_update",
            first_name=resolved_first_name,
            message=rendered_text,
            requires_template=True,
            template_name=template_name,
            template_params=params,
            quote_id=resolved_quote_id,
            status_summary=resolved_status_summary,
            product_summary=(
                product_summary
                if product_summary is not None
                else (quote_meta["product_summary"] or (contact.interested_product if contact else ""))
            ),
            grand_total_inr=(
                grand_total_inr
                if grand_total_inr is not None
                else quote_meta["grand_total_inr"]
            ),
            pdf_url=resolved_pdf_url,
            contact_name=(contact.name if contact and contact.name else resolved_first_name),
        )
        try:
            res = self._post_webhook(
                campaign_url,
                "handoff_approval_whatsapp",
                norm_phone,
                payload,
            )
        except (httpx.HTTPError, ValueError, CreditLimitExceededError, RuntimeError) as exc:
            err_entry: dict[str, Any] = {
                "channel": "whatsapp",
                "phone": norm_phone,
                "text": text,
                "requires_template": True,
                "template_name": template_name,
                "template_params": params,
                "status": "FAILED",
                "reason": str(exc),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            self.db.add(
                KippsOutbox(
                    mode="live",
                    channel="whatsapp",
                    phone=norm_phone,
                    payload_json=json.dumps(err_entry, ensure_ascii=False),
                )
            )
            self.db.commit()
            return err_entry

        response_ids = _extract_campaign_response_ids(res.get("response"))
        campaign_uuid = extract_campaign_uuid_from_webhook_url(campaign_url)
        sent_entry: dict[str, Any] = {
            "channel": "whatsapp",
            "phone": norm_phone,
            "text": rendered_text,
            "requires_template": True,
            "template_name": template_name,
            "template_params": params,
            "status": "SENT",
            "delivery_status": "SENT",
            "http_status": res.get("http_status"),
            "campaign_uuid": campaign_uuid or response_ids.get("campaign_uuid") or "",
            "response_ids": response_ids,
            **response_ids,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self.db.add(
            KippsOutbox(
                mode="live",
                channel="whatsapp",
                phone=norm_phone,
                payload_json=json.dumps(sent_entry, ensure_ascii=False),
            )
        )
        backfill_id = (
            response_ids.get("contact_id")
            or response_ids.get("uuid")
            or response_ids.get("lead_id")
            or response_ids.get("lead_uuid")
        )
        _backfill_contact_mirror_id(self.db, norm_phone, backfill_id)
        self.db.commit()
        return {
            **res,
            "status": "SENT",
            "template_name": template_name,
            "template_params": params,
            "rendered_text": rendered_text,
        }

    def trigger_voice_call(
        self, phone: str, script_context: dict[str, Any]
    ) -> dict[str, Any]:
        norm_phone = normalize_phone(phone)
        self._enforce_credit_limit()
        if not self.settings.KIPPS_VOICE_ENABLED:
            raise RuntimeError(
                "Voice calls are disabled (KIPPS_VOICE_ENABLED=false)"
            )
        contact = self._get_local_contact(norm_phone)
        payload = self._build_campaign_contact_payload(
            norm_phone,
            contact,
            event_type="voice_fallback",
            **(script_context or {}),
        )
        return self._post_webhook(
            self.settings.KIPPS_VOICE_WEBHOOK_URL,
            "voice_call",
            norm_phone,
            payload,
        )

    def handoff_to_human(
        self, phone: str, summary: ConversationSummary, sync_remote: bool = True
    ) -> dict[str, Any]:
        norm_phone = normalize_phone(phone)
        local = self._get_local_contact(norm_phone)
        target_stage = local.stage if local is not None else summary.current_stage
        updated = _update_mirror_stage_and_tags(
            self.db,
            norm_phone,
            target_stage,
            ["Needs Human Review"],
            {
                "owner_brief": summary.owner_brief,
                "next_best_action": summary.next_best_action,
            },
            "kipps",
        )
        self.db.commit()

        assignee = (self.settings.KIPPS_DEFAULT_ASSIGNEE_ID or "").strip() or None
        if not sync_remote:
            return {
                "status": "queued",
                "action": "human_handoff",
                "contact_id": updated.contact_id,
                "assignee": assignee,
            }

        synced = self._sync_contact_rest(updated, assignee=assignee)

        target_url = (
            (self.settings.KIPPS_HANDOFF_WEBHOOK_URL or "").strip()
            or (self.settings.KIPPS_CRM_SYNC_WEBHOOK_URL or "").strip()
        )
        if not target_url:
            return {
                "status": "sent",
                "action": "human_handoff",
                "contact_id": synced.contact_id,
                "assignee": assignee,
            }

        payload = self._build_campaign_contact_payload(
            norm_phone,
            synced,
            event_type="human_handoff",
            escalated=True,
            lead_stage=summary.current_stage.value,
            lead_score=summary.lead_score,
            intent=summary.intent.value,
            budget_inr=summary.budget_inr,
            next_best_action=summary.next_best_action,
            owner_brief=summary.owner_brief,
            actions_taken_csv=", ".join(summary.actions_taken),
        )
        return self._post_webhook(target_url, "human_handoff", norm_phone, payload)

    def verify_credentials(self) -> dict[str, Any]:
        url = f"{self.base_url}/tenant/organizations/"
        try:
            resp = self._http_get(url)
            resp.raise_for_status()
            data: Any = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            return {"valid": False, "error": str(exc)}

        if isinstance(data, list):
            org = data[0] if data and isinstance(data[0], dict) else {}
        elif isinstance(data, dict) and isinstance(data.get("results"), list):
            results = data["results"]
            org = results[0] if results and isinstance(results[0], dict) else {}
        elif isinstance(data, dict):
            org = data
        else:
            org = {}

        return {
            "valid": True,
            "organization_id": org.get("id"),
            "organization_name": org.get("name"),
            "available_credits": org.get("available_credits"),
            "can_use_own_api_key": org.get("can_use_own_api_key"),
            "whatsapp_integration_allowed": org.get("whatsapp_integration_allowed"),
            "plan_name": org.get("plan_name"),
        }

    def fetch_campaign_whatsapp_statuses(
        self, campaign_uuid: str
    ) -> list[dict[str, Any]]:
        """Poll `GET /campaign/whatsapp-status/{campaign_uuid}/` for LeadStatus delivery/read receipts."""
        self.last_status_error = None
        clean_uuid = (campaign_uuid or "").strip()
        if not clean_uuid:
            return []
        url = f"{self.base_url}/campaign/whatsapp-status/{clean_uuid}/"
        try:
            resp = self._http_get(url)
            if resp.status_code >= 400:
                err_msg = f"HTTP {resp.status_code}: {(resp.text or '').strip()[:300]}"
                logger.warning(
                    "Kipps whatsapp-status polling failed for campaign %s: %s",
                    clean_uuid,
                    err_msg,
                )
                self.last_status_error = err_msg
                return []
            data: Any = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            err_msg = str(exc).strip() or type(exc).__name__
            logger.warning(
                "Kipps whatsapp-status polling failed for campaign %s: %s",
                clean_uuid,
                err_msg,
            )
            self.last_status_error = err_msg
            return []

        if isinstance(data, list):
            return [row for row in data if isinstance(row, dict)]
        if isinstance(data, dict):
            return _extract_items_list(data)
        return []

    def fetch_contact_phone_by_uuid(self, contact_uuid: str) -> Optional[str]:
        """Look up a Kipps contact phone number by UUID via `GET /api/v1/contacts/contacts/{uuid}/`."""
        clean_uuid = (contact_uuid or "").strip()
        if not clean_uuid or not _is_valid_uuid(clean_uuid):
            return None
        url = f"{self.base_url}/api/v1/contacts/contacts/{clean_uuid}/"
        try:
            resp = self._http_get(url)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "Kipps contact lookup by uuid %s failed: %s", clean_uuid, exc
            )
            return None

        if isinstance(body, dict):
            raw_phone = body.get("phone_number") or body.get("phone")
            if isinstance(raw_phone, str) and raw_phone.strip():
                try:
                    return normalize_phone(raw_phone.strip())
                except ValueError:
                    return None
        return None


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
