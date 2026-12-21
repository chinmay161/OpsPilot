# OpsPilot Workflow-Gap Digest (`sim/DIGEST.md`)

All tests ran in strict `KIPPS_MODE=mock`, `LLM_MODE=mock`, isolated SQLite mode (zero app edits, zero live calls, zero secrets).

- **Phase 2 Matrix (186 cells):** 81 `HANDLED_OK`, 93 `INCONSISTENT_STATE`, 4 `NO_OP_SILENT`, 8 `UNDEFINED`.
- **Phase 3 Scenarios (1,050):** 505 passed, 545 failed (12 root-cause clusters).
- **Targeted Bug Probes:** **11 / 11 confirmed.**
- **Note on task premise:** A basic counter-offer (`counter_discount_pct`, `Send Counter-Offer` button, `COUNTER` WA command) **already exists** — the real gaps are the P0/P1 bugs and missing actions around it.

---

## Top 15 Gaps

| ID | Title | Category | Actor | Exact trigger | Observed behaviour | Expected behaviour | Evidence | Severity | Minimal fix | Effort | Judging criterion |
|---|---|---|---|---|---|---|---|---|---|---|---|
| GAP-01 | Payment link sent for unapproved `PENDING_APPROVAL` quote | Approval bypass | Customer | Ask 18% off → send `"Send me the payment link"` | Issues UPI link for unapproved 18% quote | Only link `ISSUED`/`ACCEPTED` quotes | `workflow.py:1098-1111`; `SCN-0177` (15) | **P0** | Filter `status IN ('ISSUED','ACCEPTED')` | S | Decision logic |
| GAP-02 | Customer follow-up message clears `conv.escalated = False` | State bug | Customer | Escalate 18% off → send `"Do you have chairs?"` | Escalation banner vanishes; `PENDING_APPROVAL` quote orphaned; tag stuck | Preserve `conv.escalated` until owner resolves | `workflow.py:1657`; `MTX-094` (29 cells) | **P0** | Seed `escalated = bool(conv.escalated)` in `receive_message` | S | Escalation/handoff |
| GAP-03 | `"50% advance"` parsed as **50% discount** | Money/NLU | Customer | `"Can I pay 50% advance for 10 chairs?"` | Creates 50%-off quote & escalates | Exclude advance/GST `%` from discount parser | `workflow.py:216-222,737-743`; Probe 9 | **P0** | Require discount cue; block `advance/gst/deposit` `%` | S | Decision logic |
| GAP-04 | `payment_verified=None` bypasses `WON` gate | Approval bypass | Owner/API | `POST /resolve` with `{"next_stage":"WON"}` | Marks lead `WON` + `PAID` unverified | Require `payment_verified is True` | `dashboard_service.py:725-727`; Probe 2 | **P0** | Check `payment_verified is not True` | S | Decision logic |
| GAP-05 | `COUNTER 9900001001 12%` regex bug | WA cmd | Owner | Send `COUNTER <10-digit phone> 12%` | Parses phone as discount %, errors 0–50 | Match phone-first regex first | `routes.py:244-251,278-315`; Probe 1 | **P1** | Reorder regex check | S | WhatsApp use |
| GAP-06 | `"Yes, confirm"` / `"YES"` quote acceptance escalates | Negotiation UX | Customer | Reply `"Yes, confirm"` or `"YES"` to approved quote | Treated as payment claim or gibberish → escalates | Accept `ISSUED` quote & send payment link | `workflow.py:155`; `llm_client.py:1005`; `SCN-0001` | **P1** | Handle quote acceptance when `ISSUED` quote exists | M | Workflow depth |
| GAP-07 | Default note `"Approved by owner"` sent on `Mark Lost` | UI comms | Owner | Click `Mark Lost` without editing input | Sends `"closed ... (Approved by owner)"` | Blank or action-specific default note | `app.js:455,470` | **P1** | Per-action default note / require reason | S | Escalation/handoff |
| GAP-08 | Orphan `PENDING_APPROVAL` quotes after `LOST`/multi-quote/tool | Data consistency | Owner/Sys | `Mark Lost`; 18%→15% approve; `/tools/quotation` | `PENDING_APPROVAL` remains while `escalated=False` | Close/reject all pending quotes on resolution | `dashboard_service.py:809-818`; `SCN-0106` (45) | **P1** | Bulk-close older pending quotes; escalate tool route | S | Decision logic |
| GAP-09 | Counter-offer double-click not idempotent | Idempotency | Owner | Double-click `Send Counter-Offer` | 2 `ISSUED` quotes, 2 audits, 2 WA messages | Deduplicate identical counter-offer | `dashboard_service.py:745`; `SCN-0141` (25) | **P1** | Add counter-offer idempotency check | S | Feasibility |
| GAP-10 | `escalation_reason` hidden from UI & API | Handoff UX | Owner | Inspect escalated lead | API omits field; UI shows generic banner | Persist & render exact `escalation_reason` | `routes.py:554-619`; `app.js:452-463` | **P1** | Add column on `Conversation` & show in UI | S | Escalation/handoff |
| GAP-11 | No escalation timeout; no follow-up post-approval/counter | SLA / Follow-up | System | Ignore escalated lead, or buyer silent post-counter | Sits silently forever | Owner SLA reminder + buyer follow-up after counter | `workflow.py:1303`; `SCN-0001` (270) | **P1** | Schedule reminder on escalation & follow-up on counter | M | Escalation/handoff |
| GAP-12 | `DELIVERED`/`READ` spawns duplicate `step=0` sequence | Follow-up state | System | Receive `DELIVERED` with active steps 1–4 or escalated | Dual sequence or nudge while escalated | Adjust step 1; skip if `escalated=True` | `followup_service.py:1320-1370`; `SCN-0003` (125) | **P1** | Guard `not escalated`; avoid parallel `step=0` | S | Workflow depth |
| GAP-13 | `auto_lost` & voice fail set `escalated=True` + `LOST`/`WON` | State bug | System | Exhaust Step 4 or `missed_call` on terminal lead | Terminal stage marked escalated; mock misses tag | Don't escalate terminal stages; keep tag synced | `followup_service.py:712-733,986-1010`; `MTX-056` | **P1** | Terminal-stage guard + mock tag parity | S | Escalation/handoff |
| GAP-14 | Old `ISSUED` quotes not `SUPERSEDED`; UI colors them green | Quote lineage | Cust/Owner | Change qty or counter→ask 15%→approve 15% | Multiple green `ISSUED` quotes, no lineage | Supersede prior quote; add version link; gray badge | `dashboard_service.py:667`; `app.js:504`; `SCN-0004` (60) | **P1** | Supersede old `ISSUED`; fix badge class | M | Workflow depth |
| GAP-15 | Bulk discount overridden by worse requested % (5% vs 8%) | Pricing math | Customer | `"5% discount on 25 chairs"` (bulk tier 8%) | Quotes 5% instead of eligible 8% | Apply `max(requested, bulk)` for bulk qty | `business_actions.py:81-86`; `SCN-0002` (10) | **P1** | Preserve eligible bulk tier floor | S | Decision logic |

---

## Complete Counter-Offer Design Analysis

Because OpsPilot already has a minimal `counter_discount_pct` path, upgrading it to a **production-grade negotiation ladder** requires these targeted changes:

### 1. Database Tables & Columns (`app/db/models.py`)
- **`quotations` additions:**
  - `version: int` (default `1`), `parent_quote_id: str | None` (FK → `quotations.quote_id`) to link `18% (v1, SUPERSEDED) → 12% (v2, SUPERSEDED) → 15% (v3, ACCEPTED/PAID)`.
  - `min_qty_condition: int | None` (for MOQ counters: `"12% only on 25+ units"`).
  - `valid_until: datetime` (locked 7-day expiry, extendable by owner).
  - `price_locked_json: str` (snapshot unit prices so sheet hikes don't retroactively reprice counters).
  - `decision_reason: str | None`, `decided_by: str | None`, `decided_at: datetime | None`.
  - Status enum: `DRAFT | PENDING_APPROVAL | ISSUED | COUNTER_OFFERED | SUPERSEDED | REJECTED | EXPIRED | ACCEPTED | PARTIALLY_PAID | PAID | CANCELLED`.
- **`conversations` additions:**
  - `escalation_reason: str | None`, `escalated_at: datetime | None`, `escalation_sla_due_at: datetime | None`.
  - `assignee_id: str | None`, `snoozed_until: datetime | None`, `bot_paused: bool`.
- **New `audit_logs` table:** `id`, `phone`, `actor` (`owner|customer|system`), `action` (`APPROVE|COUNTER|REJECT|MOQ_COUNTER|CUSTOM_MSG|REOPEN|NOTE`), `quote_id`, `prev_state_json`, `new_state_json`, `note`, `is_private`, `idempotency_key` (unique), `created_at`.
- **New `payments` table:** `payment_id`, `phone`, `quote_id`, `amount_inr`, `type` (`ADVANCE|BALANCE|FULL`), `reference` (UTR), `verified_by`, `verified_at`.

### 2. API Endpoints (`app/api/routes.py`)
- **`POST /api/v1/conversations/{phone}/resolve`** — extend `action` to:
  - `APPROVE_AS_REQUESTED` (supersedes other pending quotes)
  - `COUNTER_OFFER` (accepts `counter_discount_pct` OR `target_total_inr`, optional `min_qty`, `valid_days`, `reason`, `idempotency_key`; **requires** existing quote or explicit SKU+qty; supersedes prior `ISSUED`/`PENDING_APPROVAL`; re-arms buyer follow-up sequence)
  - `REJECT_KEEP_OPEN` (marks `PENDING_APPROVAL` as `REJECTED`, keeps lead in `NEGOTIATION`/`QUOTATION_SENT`, sends polite decline with reason)
  - `REQUEST_MOQ` (counter conditioned on larger quantity)
  - `DISMISS_ESCALATION` (clears escalation without changing stage)
- **New `POST /api/v1/conversations/{phone}/message`** — send custom WhatsApp reply (free-text or template) with audit entry and optional `keep_escalated` toggle.
- **New `POST /api/v1/conversations/{phone}/notes`** — private internal notes never sent to customer.
- **New `POST /api/v1/conversations/{phone}/reopen`** — explicit `LOST → QUALIFIED/NEGOTIATION` transition.
- **New `POST /api/v1/quotations/{quote_id}/extend`** — extend `valid_until`.
- **WhatsApp Owner Commands (`_try_handle_owner_command`):** fix `COUNTER <phone> <pct>` ordering; add `REJECT <phone> [reason]`, `MSG <phone> <text>`, `NOTE <phone> <text>`, `REOPEN <phone>`, and accept `WON <phone> <UTR>` reference.

### 3. Dashboard Controls (`app/static/app.js` / `index.html`)
- Show `escalation_reason` chip on Kanban card and top of Inspector escalation box.
- Expose **Counter-Offer** for all non-terminal leads (not only escalated ones).
- Add **live INR preview** next to Counter % input (`Subtotal → Discount → 18% GST → Grand Total`).
- Add action buttons: **Decline (Keep Open)**, **Request Larger Qty (MOQ)**, **Send Custom Message**, **Private Note**, **Reopen Lead** (on `LOST`).
- Fix default note trap (clear `#resolve-note-input` or use action-specific text + confirmation modal on `Mark Lost` and `Reset`).
- Show quote lineage chain (`v1 18% SUPERSEDED` in gray → `v2 12% COUNTER_OFFERED` in indigo → `v3 15% ACCEPTED` in green) and disable/hide `Download GST PDF` or watermark `DRAFT/PENDING/SUPERSEDED` quotes.

### 4. Kipps Template Variables & CRM Sync Fields
Existing escalation template (`opspilot_order_escalation_update`) uses 3 positional variables `{{1}} first_name`, `{{2}} quote_id`, `{{3}} status_summary`. To avoid brittle string cramming, add/update flat top-level payload keys:
- `quote_version` (e.g. `"2"`), `parent_quote_id`, `requested_discount_pct`, `offered_discount_pct`, `min_qty_condition`, `subtotal_inr`, `discount_inr`, `gst_inr`, `grand_total_inr`, `valid_until`, `pdf_url`, `decision_type` (`approved|counter|rejected|moq_counter`), `decision_reason`.
- Dedicated WhatsApp template `opspilot_counter_offer_v1`:
  > *"Hi {{1}}, regarding Quote {{2}} ({{3}}): our best offer is {{4}}% off (Total ₹{{5}}, valid until {{6}}). {{7}} Reply YES to accept or share your preferred qty."*
- Kipps Contact `custom_fields` synced on every decision:
  - `active_quote_id`, `active_quote_status`, `active_quote_version`, `original_requested_discount_pct`, `offered_discount_pct`, `negotiation_round`, `escalation_reason`, `last_owner_decision`, `last_owner_decision_at`, `valid_until`, `next_best_action`, `owner_brief`.
