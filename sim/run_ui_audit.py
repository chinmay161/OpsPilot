"""Phase 5: Static UI <-> API <-> State audit script.

Checks app/static/app.js, app/static/index.html, and app/api/routes.py for:
- API routes with no dashboard UI button
- Misleading button labels / default values
- Missing confirmations / missing state checks
- Missing escalation_reason exposure
"""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    routes_src = (REPO_ROOT / "app/api/routes.py").read_text(encoding="utf-8")
    appjs_src = (REPO_ROOT / "app/static/app.js").read_text(encoding="utf-8")
    html_src = (REPO_ROOT / "app/static/index.html").read_text(encoding="utf-8")
    dash_src = (REPO_ROOT / "app/services/dashboard_service.py").read_text(encoding="utf-8")

    # Extract routes
    route_matches = re.findall(r'@(?:router|public_pdf_router)\.(get|post|put|patch|delete)\("([^"]+)"', routes_src)
    routes = [(m.upper(), f"/api/v1{p}") for m, p in route_matches]

    uncalled_by_ui = []
    for method, path in routes:
        prefix = path.split("{")[0].rstrip("/")
        if prefix not in appjs_src:
            uncalled_by_ui.append(f"{method} {path}")

    checks = {
        "escalation_reason_in_get_conversation": '"escalation_reason"' in routes_src[routes_src.find("def get_conversation_by_phone"):routes_src.find("class ResolveEscalationRequest")],
        "default_resolve_note_approved_on_lost": 'value="Approved by owner"' in appjs_src and 'btn-resolve-lost' in appjs_src,
        "default_resolve_note_confirmed_on_lost": 'value="Confirmed by owner"' in appjs_src,
        "superseded_quote_styled_green": 'q.status === "PENDING_APPROVAL" ? "badge-rose" : "badge-emerald"' in appjs_src,
        "counter_offer_hidden_when_not_escalated": "counterOfferHtml" in appjs_src and appjs_src.find("counterOfferHtml") < appjs_src.find("Owner Stage Controls") and appjs_src.count("counterOfferHtml") == 2,
        "reset_button_has_confirm": "confirm(" in appjs_src,
        "hardcoded_ai_ready_pill": 'llmPill.textContent = "AI Ready"' in appjs_src,
        "placeholder_phone_in_simulator": '"+919876543210"' in appjs_src,
        "pipeline_tags_truncated_at_4": ".slice(0, 4)" in appjs_src,
        "no_private_note_ui": "private_note" not in appjs_src and "internal_note" not in appjs_src,
        "no_custom_message_ui": "custom-message" not in appjs_src and "send-message" not in appjs_src,
        "no_reopen_lost_ui": "reopen" not in appjs_src.lower(),
        "no_quote_edit_ui": "edit-quote" not in appjs_src and "extend" not in appjs_src.lower(),
        "no_reassign_ui": "reassign" not in appjs_src.lower(),
        "no_snooze_reminder_ui": "snooze" not in appjs_src.lower() and "reminder" not in appjs_src.lower(),
        "no_search_filter_ui": "search" not in html_src.lower() and "filter" not in html_src.lower(),
        "counter_offer_no_live_preview": "counter-preview" not in appjs_src.lower(),
        "routes_total": len(routes),
        "routes_without_ui": uncalled_by_ui,
        "resolve_won_none_bypass_in_backend": "payment_verified is False" in dash_src,
    }

    out_path = REPO_ROOT / "sim" / "ui_audit.json"
    out_path.write_text(json.dumps(checks, indent=2), encoding="utf-8")
    print(f"UI audit written to {out_path}")
    print(json.dumps(checks, indent=2))


if __name__ == "__main__":
    main()
