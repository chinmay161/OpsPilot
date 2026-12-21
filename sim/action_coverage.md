# Phase 1: Action-Coverage Audit & Negotiation Ladder (`sim/action_coverage.md`)

> **Important codebase correction vs. initial task framing:** Reading the actual repository reveals that a **basic counter-offer** (`counter_discount_pct` on `POST /api/v1/conversations/{phone}/resolve`, `Send Counter-Offer` button inside the escalation panel, and `COUNTER` WhatsApp owner command) **already exists** (`app/services/dashboard_service.py:617-755`, `app/static/app.js:440-445`, `app/api/routes.py:244-316`). However, it has significant gaps and bugs documented below.

---

## Owner Actions (Every Escalation Reason & Stage)

| # | Action a real furniture-wholesale owner needs | Status | Evidence (`file:line`) & Notes |
|---|---|---|---|
| 1 | Approve discount as requested | **EXISTS** | `btn-resolve-neg` (`app.js:459`), `APPROVE` WA cmd (`routes.py:254`). **Caveats:** only resolves latest `PENDING_APPROVAL` quote; hidden when not escalated; misleading label `"Approve (Negotiation)"`. |
| 2 | Approve at a different discount (counter-offer) | **PARTIAL** | `counter_discount_pct` (`dashboard_service.py:706-723`), `btn-resolve-counter` (`app.js:442`), `COUNTER` WA cmd (`routes.py:244-316`). **Gaps:** only shown when `escalated=True`; not idempotent; no INR preview; no quote-version linkage; fails silently if no existing quote; regex bug on bare 10-digit WA phone numbers; no follow-up scheduled after counter-offer. |
| 3 | Reject request politely with a reason (keep lead open) | **MISSING** | Only `Mark Lost` exists (`app.js:461`). Cannot decline an 18% discount with a reason while keeping the lead in `NEGOTIATION`/`QUOTATION_SENT` with the original quote active. |
| 4 | Ask customer for more info or a larger quantity (MOQ) | **MISSING** | No "Request MOQ / Clarify" action or templated conditional counter (e.g., "12% only on 25+ units"). |
| 5 | Send a custom free-text message to the customer | **MISSING** | No message composer or `POST /conversations/{phone}/message` endpoint. Only structured `resolve_escalation` notifications exist. |
| 6 | Edit quantity or items in a quote | **MISSING** | No quote update endpoint or UI editor. `generate_quotation` supports only 1 SKU per quote (`business_actions.py:72`). |
| 7 | Extend quote validity | **MISSING** | No `valid_until` DB column (`app/db/models.py:62-75`); PDF hardcodes `created_at + 7 days` (`pdf_service.py:72`). |
| 8 | Revise a quote (new version, old one superseded) | **PARTIAL** | Counter-offer sets `SUPERSEDED` **only** if previous quote was `PENDING_APPROVAL` (`dashboard_service.py:667-668`). Customer qty revision, repeat counter-offer, or approving a quote never supersedes earlier `ISSUED` or `PENDING_APPROVAL` quotes. No `parent_quote_id` or `version` column. |
| 9 | Reopen a `LOST` lead | **MISSING** | No reopen button/endpoint (`routes.py`, `app.js:465`). `_STAGE_RANK["LOST"] == 4` prevents customer replies from reopening (`workflow.py:83`). |
| 10 | Cancel an order | **MISSING** | No `orders` table (`models.py`), no cancel endpoint, no `CANCELLED` quote/order status. Orders are read-only JSON in `config/business_config.json:93-120`. |
| 11 | Split or partially fulfil an order (backorder) | **PARTIAL** | `generate_quotation` calculates `backorder_qty` and `estimated_dispatch_days` (`business_actions.py:106-108`), but never reserves/decrements stock, never tracks split shipments, and has no fulfilment workflow. |
| 12 | Record an advance or partial payment | **MISSING** | Only boolean `payment_verified` + single `payment_reference` on `WON` (`dashboard_service.py:712-713`). No `payments` table, no partial balance tracking, no `PARTIALLY_PAID` status. |
| 13 | Add a private internal note (not sent to customer) | **MISSING** | Every `resolve_escalation` note is sent to the customer in WhatsApp (`dashboard_service.py:948-972`). No private notes table/UI. |
| 14 | Reassign lead to another salesperson | **MISSING** | Only static `KIPPS_DEFAULT_ASSIGNEE_ID` env var on live handoff (`kipps_client.py:1656`). No per-lead assignee column or UI control. |
| 15 | Snooze or set a reminder | **MISSING** | No snooze/reminder endpoint or UI control. Escalated leads have no reminder or SLA timer at all. |
| 16 | Resolve escalation without changing the stage | **PARTIAL** | API allows passing current `next_stage`, but UI only offers `Approve (Negotiation)`, `Verify Payment & Mark Won`, and `Mark Lost` (`app.js:458-462`) — no `"Dismiss / Clear Escalation"` button. |

---

## Customer Actions

| # | Customer situation | Status | Evidence (`file:line`) & Notes |
|---|---|---|---|
| 1 | Counter-counter-offer ("can you do 12%?", "then 15%?") | **PARTIAL** | Creates a new `PENDING_APPROVAL` quote each turn (`workflow.py:1012`), leaving prior `ISSUED` counter-offer active with no version link (`SCN-0036`). |
| 2 | Change quantity or SKU after a quote | **PARTIAL** | Generates another `ISSUED` quote without superseding the previous `ISSUED` quote (`SCN-0004`, 60 scenario failures). |
| 3 | Ask to cancel quote or order | **MISSING** | No `CANCEL` intent (`schemas.py:27-36`); falls into `GENERAL_SUPPORT` (`MTX-040`, `MTX-071`, `MTX-133`, `MTX-164`). |
| 4 | Ask for GST invoice or change GSTIN | **MISSING** | No customer GSTIN field in `KippsContact` or DB; PDF uses hardcoded supplier GSTIN (`pdf_service.py:17`) and has no invoice generation (`MTX-049`). |
| 5 | Change delivery city / address after quote | **PARTIAL** | Updates `contact.city` if extracted (`workflow.py:1218`), but never recalculates freight/IGST vs CGST+SGST (`pdf_service.py:143` hardcodes CGST 9% + SGST 9% even for out-of-state buyers!). |
| 6 | Ask for a second quote (multi-item or separate deal) | **PARTIAL** | Only 1 SKU per quote (`business_actions.py:72`). Second quote overwrites `custom_fields.last_quote_id` (`workflow.py:1244`). |
| 7 | Message after `WON` | **PARTIAL** | Stage stays `WON`; generates quote with **no follow-ups** (`followup_service.py:397`); payment claims re-escalate a closed `WON` deal (`workflow.py:1165`). |
| 8 | Message after `LOST` | **MISSING** | Stage stays `LOST` forever (`_STAGE_RANK["LOST"] == 4`); no reopen flow; no follow-ups scheduled. |
| 9 | Send an image or voice note (e.g. payment screenshot) | **MISSING** | `InboundMessageEvent` (`schemas.py:55-62`) accepts only `text: str`; no media URL, OCR, or audio transcription handling. |
| 10 | Complain (damaged goods / wrong item / delay) | **PARTIAL** | Keywords trigger escalation (`llm_client.py:998`), but no ticket/RMA/replacement workflow exists. |
| 11 | Ask for a human | **EXISTS** | `_EXPLICIT_ESCALATION_PHRASES` (`workflow.py:109-123`). **Caveat:** substring match triggers false positives on `"I am the owner of TechPark"`! |
| 12 | Silence after owner approval / counter-offer | **MISSING** | `handle_escalation` cancelled follow-ups (`workflow.py:1303`), and `resolve_escalation` schedules **zero** follow-ups after approval or counter-offer! |

---

## Negotiation Ladder Trace (Probe #10 in `sim/scenario_summary.json`)

Simulated end-to-end: **Customer asks 18% → Owner counters 12% → Customer asks 15% → Owner approves 15% → Customer pays**.

Actual persisted `quotations` rows from Probe #10 (`+919900001010`):
```json
[
  {"quote_id": "QT-61A701E3", "discount_pct": 18.0, "status": "SUPERSEDED", "total_inr": 406392.0},
  {"quote_id": "QT-FC3094CF", "discount_pct": 12.0, "status": "ISSUED",     "total_inr": 436128.0},
  {"quote_id": "QT-E6303EFD", "discount_pct": 15.0, "status": "PAID",       "total_inr": 421260.0}
]
```

Every step where the system **cannot cleanly represent** this ladder:
1. **Quote version linkage missing:** `QT-61A701E3`, `QT-FC3094CF`, and `QT-E6303EFD` have NO `parent_quote_id`, `version`, or `deal_id`. The UI renders them in flat reverse-chronological order with no negotiation chain.
2. **Stale active quote left behind:** After the customer asked 15% (`QT-E6303EFD`) and the owner approved 15%, the owner's 12% counter-offer (`QT-FC3094CF`) remained **`ISSUED`** (styled green in UI, identical to an active quote!). There is no single authoritative active quote.
3. **Structured audit trail missing:** All owner counter-offers and approvals are jammed into `Conversation.messages_json` as `role="system"` strings instead of a queryable `audit_logs` / `negotiation_events` table.
4. **Silence after counter-offer has no follow-up:** If the customer stops replying after step 2 (`counter 12%`), zero follow-up reminders are scheduled.
5. **Customer acceptance breaks flow:** If at step 2 the customer says `"Yes, confirm"` (as prompted by the approval template!), `workflow.py:155` escalates it as `"Customer reported payment/confirmation"` instead of issuing a payment link. If they say `"YES"`, mock LLM classifies it as gibberish (confidence 0.45) and escalates!
6. **Script mismatch on notifications:** For `hi_latn` / `mr_latn` buyers, `resolve_escalation` (`dashboard_service.py:1066`) drops into English instead of Roman Hinglish / Roman Marathi.
7. **Kipps sync fields incomplete:** `custom_fields` stores only `last_quote_id`, `last_quote_total_inr`, and `counter_discount_pct` — it has NO `negotiation_round`, `original_requested_discount_pct`, `approved_discount_pct`, `active_quote_status`, or `superseded_quote_ids`.
8. **Double-click safety broken on counter-offers:** Calling `resolve_escalation(..., counter_discount_pct=12.0)` twice creates **two** `ISSUED` counter-offer quotes, **two** audit entries, and **two** WhatsApp messages (`SCN-0141`).
