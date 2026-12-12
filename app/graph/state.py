"""Typed state definition for the OpsPilot LangGraph workflow."""

from __future__ import annotations

from typing import Any, Optional, TypedDict


class OpsPilotState(TypedDict, total=False):
    """Shared state dictionary passed across all OpsPilot LangGraph nodes."""

    event: dict[str, Any]
    normalized_phone: str
    duplicate_ignored: bool
    send_via_kipps: bool
    contact: dict[str, Any]
    is_returning_customer: bool
    history: list[dict[str, Any]]
    qualification: dict[str, Any]
    selected_workflow: str
    business_action_result: dict[str, Any]
    actions_taken: list[str]
    new_stage: str
    tags_to_apply: list[str]
    escalated: bool
    escalation_reason: Optional[str]
    summary: dict[str, Any]
    reply_text: str
    kipps_agent_directives: dict[str, Any]
    scheduled_followups: list[dict[str, Any]]
    cancelled_followups_count: int
    trace: list[dict[str, Any]]
