"""One-command idempotent Kipps.AI CRM custom-fields and tags bootstrap script."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
from typing import Any, Optional

import httpx

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from app.core.config import get_settings

REQUIRED_CUSTOM_FIELDS: tuple[dict[str, Any], ...] = (
    {
        "name": "lead_stage",
        "type": "single_select",
        "options": ["NEW_LEAD", "QUALIFIED", "QUOTATION_SENT", "NEGOTIATION", "WON", "LOST"],
    },
    {"name": "lead_score", "type": "number"},
    {
        "name": "priority",
        "type": "single_select",
        "options": ["LOW", "MEDIUM", "HIGH"],
    },
    {"name": "budget_inr", "type": "number"},
    {"name": "interested_product", "type": "text"},
    {"name": "city", "type": "text"},
    {"name": "business_name", "type": "text"},
    {
        "name": "language",
        "type": "single_select",
        "options": ["en", "hi", "mr"],
    },
    {"name": "next_best_action", "type": "text"},
    {"name": "owner_brief", "type": "text"},
)

REQUIRED_TAGS: tuple[str, ...] = (
    "Hot Lead",
    "Returning Customer",
    "Bulk Order",
    "Discount Requested",
    "Payment Pending",
    "Payment Claimed - Verify",
    "Appointment Booked",
    "Needs Human Review",
    "Owner Reviewed",
    "Voice Fallback Triggered",
    "Voice Re-engaged",
    "Voice Unanswered",
    "Lang:EN",
    "Lang:HI",
    "Lang:MR",
)


def _extract_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict) and isinstance(payload.get("results"), list):
        return [item for item in payload["results"] if isinstance(item, dict)]
    if isinstance(payload, dict):
        return [payload]
    return []


def bootstrap_kipps_crm(
    base_url: str,
    api_key: str,
    apply: bool = False,
    http_client: Optional[httpx.Client] = None,
) -> dict[str, Any]:
    """Inspect Kipps organization, create missing custom fields and tags idempotently, and list campaigns/WhatsApp."""
    clean_base = base_url.rstrip("/")
    headers = {
        "Authorization": f"Api-Key {api_key}",
        "Content-Type": "application/json",
    }
    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=15.0)

    try:
        # 1. Organization & credits
        org_resp = client.get(f"{clean_base}/tenant/organizations/", headers=headers)
        org_resp.raise_for_status()
        orgs = _extract_list(org_resp.json())
        org = orgs[0] if orgs else {}

        # 2. Custom fields
        cf_resp = client.get(f"{clean_base}/api/v1/contacts/custom-fields/", headers=headers)
        cf_resp.raise_for_status()
        existing_cf = _extract_list(cf_resp.json())
        existing_cf_names = {
            str(item.get("name") or "").strip().lower() for item in existing_cf
        }

        custom_fields_created: list[str] = []
        custom_fields_planned: list[str] = []
        custom_fields_existing: list[str] = []
        for field_spec in REQUIRED_CUSTOM_FIELDS:
            fname = field_spec["name"]
            if fname.lower() in existing_cf_names:
                custom_fields_existing.append(fname)
                continue
            if apply:
                post_resp = client.post(
                    f"{clean_base}/api/v1/contacts/custom-fields/",
                    headers=headers,
                    json=field_spec,
                )
                post_resp.raise_for_status()
                custom_fields_created.append(fname)
            else:
                custom_fields_planned.append(fname)

        # 3. Tags
        tags_resp = client.get(f"{clean_base}/api/v1/contacts/tags/", headers=headers)
        tags_resp.raise_for_status()
        existing_tags = _extract_list(tags_resp.json())
        existing_tag_names = {
            str(item.get("name") or "").strip().lower() for item in existing_tags
        }

        tags_created: list[str] = []
        tags_planned: list[str] = []
        tags_existing: list[str] = []
        for tag_name in REQUIRED_TAGS:
            if tag_name.lower() in existing_tag_names:
                tags_existing.append(tag_name)
                continue
            if apply:
                post_tag = client.post(
                    f"{clean_base}/api/v1/contacts/tags/",
                    headers=headers,
                    json={"name": tag_name},
                )
                post_tag.raise_for_status()
                tags_created.append(tag_name)
            else:
                tags_planned.append(tag_name)

        # 4. Campaigns & WhatsApp integrations (non-fatal if empty or restricted)
        campaigns: list[dict[str, Any]] = []
        try:
            camp_resp = client.get(f"{clean_base}/campaign/campaigns/", headers=headers)
            if camp_resp.status_code < 400:
                campaigns = _extract_list(camp_resp.json())
        except httpx.HTTPError:
            campaigns = []

        whatsapp_users: list[dict[str, Any]] = []
        try:
            wa_resp = client.get(
                f"{clean_base}/integrations/whatsapp-user/", headers=headers
            )
            if wa_resp.status_code < 400:
                whatsapp_users = _extract_list(wa_resp.json())
        except httpx.HTTPError:
            whatsapp_users = []

        return {
            "mode": "apply" if apply else "dry_run",
            "organization": {
                "id": org.get("id"),
                "name": org.get("name"),
                "available_credits": org.get("available_credits"),
                "can_use_own_api_key": org.get("can_use_own_api_key"),
            },
            "custom_fields": {
                "existing": custom_fields_existing,
                "created": custom_fields_created,
                "planned": custom_fields_planned,
            },
            "tags": {
                "existing": tags_existing,
                "created": tags_created,
                "planned": tags_planned,
            },
            "campaigns": [
                {
                    "uuid": c.get("uuid") or c.get("id"),
                    "name": c.get("name"),
                    "audience_source": c.get("audience_source"),
                    "status": c.get("status"),
                }
                for c in campaigns
            ],
            "whatsapp_users": [
                {
                    "uuid": w.get("uuid") or w.get("id"),
                    "whatsapp_number": w.get("whatsapp_number"),
                }
                for w in whatsapp_users
            ],
        }
    finally:
        if owns_client:
            client.close()


def _print_summary(report: dict[str, Any]) -> None:
    org = report["organization"]
    print(f"Mode: {report['mode'].upper()}")
    print(
        f"Organization: {org.get('name') or 'Unknown'} "
        f"| available_credits={org.get('available_credits')} "
        f"| can_use_own_api_key={org.get('can_use_own_api_key')}"
    )

    cf = report["custom_fields"]
    print(
        f"Custom Fields -> existing={len(cf['existing'])}, "
        f"created={len(cf['created'])}, planned={len(cf['planned'])}"
    )
    if cf["created"]:
        print(f"  Created fields: {', '.join(cf['created'])}")
    if cf["planned"]:
        print(f"  Planned fields (--apply to create): {', '.join(cf['planned'])}")

    tags = report["tags"]
    print(
        f"Tags -> existing={len(tags['existing'])}, "
        f"created={len(tags['created'])}, planned={len(tags['planned'])}"
    )
    if tags["created"]:
        print(f"  Created tags: {', '.join(tags['created'])}")
    if tags["planned"]:
        print(f"  Planned tags (--apply to create): {', '.join(tags['planned'])}")

    print(f"Connected WhatsApp numbers ({len(report['whatsapp_users'])}):")
    for wa in report["whatsapp_users"]:
        print(f"  - {wa.get('whatsapp_number')} (uuid={wa.get('uuid')})")

    print(f"Campaigns ({len(report['campaigns'])}):")
    for camp in report["campaigns"]:
        print(
            f"  - {camp.get('name')} | uuid={camp.get('uuid')} "
            f"| source={camp.get('audience_source')} | status={camp.get('status')}"
        )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Idempotently bootstrap Kipps.AI custom fields and tags for OpsPilot."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview missing custom fields and tags without creating them (default).",
    )
    group.add_argument(
        "--apply",
        action="store_true",
        help="Create missing custom fields and tags in Kipps.AI.",
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    api_key = (settings.KIPPS_API_KEY or "").strip()
    if not api_key:
        print(
            "Error: KIPPS_API_KEY is empty. Set KIPPS_API_KEY in .env or environment first.",
            file=sys.stderr,
        )
        return 1

    report = bootstrap_kipps_crm(
        base_url=settings.KIPPS_API_BASE_URL,
        api_key=api_key,
        apply=bool(args.apply),
    )
    _print_summary(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
