"""Shared Pydantic v2 domain enums and schemas."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field


class LeadStage(str, Enum):
    NEW_LEAD = "NEW_LEAD"
    QUALIFIED = "QUALIFIED"
    QUOTATION_SENT = "QUOTATION_SENT"
    NEGOTIATION = "NEGOTIATION"
    WON = "WON"
    LOST = "LOST"


class Priority(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class Intent(str, Enum):
    PRODUCT_ENQUIRY = "PRODUCT_ENQUIRY"
    INVENTORY_ENQUIRY = "INVENTORY_ENQUIRY"
    BULK_PURCHASE = "BULK_PURCHASE"
    APPOINTMENT_BOOKING = "APPOINTMENT_BOOKING"
    ORDER_STATUS = "ORDER_STATUS"
    PAYMENT_ENQUIRY = "PAYMENT_ENQUIRY"
    DISCOUNT_REQUEST = "DISCOUNT_REQUEST"
    GENERAL_SUPPORT = "GENERAL_SUPPORT"


class FollowUpStatus(str, Enum):
    PENDING = "PENDING"
    SENT = "SENT"
    CANCELLED = "CANCELLED"
    ESCALATED = "ESCALATED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class FollowUpChannel(str, Enum):
    WHATSAPP = "WHATSAPP"
    VOICE = "VOICE"
    OWNER_ALERT = "OWNER_ALERT"


class InboundMessageEvent(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    message_id: str
    phone: str
    sender_name: Optional[str] = None
    text: str
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    channel: str = "whatsapp"


class KippsContact(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    contact_id: Optional[str] = None
    phone: str
    name: Optional[str] = None
    city: Optional[str] = None
    business: Optional[str] = None
    budget_inr: Optional[int] = None
    interested_product: Optional[str] = None
    lead_score: int = Field(default=0, ge=0, le=100)
    priority: Priority = Priority.MEDIUM
    stage: LeadStage = LeadStage.NEW_LEAD
    tags: list[str] = Field(default_factory=list)
    custom_fields: dict[str, Any] = Field(default_factory=dict)


class QualificationResult(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    language: str = "en"
    intent: Intent = Intent.PRODUCT_ENQUIRY
    secondary_intents: list[Intent] = Field(default_factory=list)
    extracted_entities: dict[str, Any] = Field(default_factory=dict)
    budget_inr: Optional[int] = None
    priority: Priority = Priority.MEDIUM
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    lead_score: int = Field(default=50, ge=0, le=100)
    next_best_action: str = ""
    needs_escalation: bool = False
    escalation_reason: Optional[str] = None


class ConversationSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    intent: Intent = Intent.PRODUCT_ENQUIRY
    budget_inr: Optional[int] = None
    products: list[str] = Field(default_factory=list)
    actions_taken: list[str] = Field(default_factory=list)
    lead_score: int = Field(default=50, ge=0, le=100)
    next_best_action: str = ""
    current_stage: LeadStage = LeadStage.NEW_LEAD
    sentiment: str = "neutral"
    owner_brief: str = ""
