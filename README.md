# OpsPilot — Stateful LangGraph AI Operations Engine

**OpsPilot** is a stateful **LangGraph AI Operations Engine** built for **Apex Furniture Studio** (B2B Commercial Furniture Wholesale, Pune) on FastAPI, LiteLLM multi-provider failover, and Kipps.AI. It pairs LLM intent classification and multilingual WhatsApp NLU (`en`, `hi`, `mr`) with **deterministic Python guardrails** for INR pricing, 18% GST math, stock availability checks, slot collision checks, discount approval caps, and non-regressive CRM stage transitions.

---

## End-to-End Architecture

```text
Customer (WhatsApp: EN / HI / MR) or Owner (APPROVE / WON / LOST commands)
        │
        ▼
Kipps.AI WhatsApp Agent (BYOK)
  │  └─ Calls API Function: POST /api/v1/ops/process (or POST /api/v1/webhooks/kipps)
  ▼
FastAPI + 10-Node Stateful LangGraph Engine (OpsPilot, per-phone lock)
  ├─ 1. Idempotency + Cancel Pending Follow-ups (Postgres / SQLite)
  ├─ 2. LLM Call 1 (LiteLLM Failover + Timeout): Language, Intent(s), Entities, Score
  ├─ 3. Deterministic Business Actions: Inventory, Stock-Aware GST Quote + PDF, Slot-Safe Booking, Orders, UPI Links
  ├─ 4. Deterministic CRM + Policy Guardrails (<=10% discount, >=0.70 confidence, no customer self-WON)
  ├─ 5. Escalation Handoff OR 4-Step Follow-up Sequence (24h/12h WA Template -> 48h WA Template -> 72h Voice -> 76h Owner)
  └─ 6. LLM Call 2 (with Multi-Turn History): Grounded WhatsApp Reply + Deterministic English Owner Summary
        │
        ├──► Returns reply_text + kipps_agent_directives (tags, human assign, owner brief)
        ├──► Kipps CRM Sync Webhook (1 consolidated sync per turn)
        ├──► Kipps Outbound Follow-up (24h window template metadata) / Voice Fallback Webhooks
        ├──► B2B GST PDF Quotation Endpoint (GET /api/v1/quotations/{quote_id}/pdf)
        └──► OpsPilot Operations Dashboard (GET /) for Pipeline, Outbox, Follow-ups & Owner Resolution
```

### 10-Node LangGraph Workflow

```mermaid
flowchart TD
    START([__start__]) --> receive_message
    receive_message -. duplicate .-> END([__end__])
    receive_message -. new turn .-> load_contact
    load_contact --> analyze_and_qualify
    analyze_and_qualify -. actionable intent .-> execute_business_action
    analyze_and_qualify -. general support .-> crm_update
    execute_business_action --> crm_update
    crm_update -. escalated .-> handle_escalation
    crm_update -. normal .-> schedule_followups
    handle_escalation --> generate_summary
    schedule_followups --> generate_summary
    generate_summary --> compose_reply
    compose_reply --> persist_and_send
    persist_and_send --> END
```

---

## Core Capabilities

| Capability | Implementation in OpsPilot |
| --- | --- |
| **Kipps Contacts & Persistent Outbox** | `app/integrations/kipps_client.py` (`MockKippsClient` backed by `kipps_outbox` + `contacts_mirror`, `LiveKippsClient` via Kipps Webhook Triggers) |
| **WhatsApp AI Agent & Owner Commands** | `POST /api/v1/ops/process` + `POST /api/v1/webhooks/kipps` supporting `OWNER_PHONE` commands (`APPROVE <phone>`, `WON <phone>`, `LOST <phone>`) |
| **10-Node Stateful LangGraph** | `receive_message` → `load_contact` → `analyze_and_qualify` → `execute_business_action` (primary + secondary intent) → `crm_update` → `schedule_followups` / `handle_escalation` → `generate_summary` → `compose_reply` → `persist_and_send` |
| **Deterministic Business Operations** | `app/services/business_actions.py` (`lookup_inventory`, stock-aware `generate_quotation` w/ 18% GST, slot-collision-safe `book_appointment`, `lookup_order` on seeded orders, `generate_payment_link`) |
| **B2B GST PDF Quotations** | `app/services/pdf_service.py` + `GET /api/v1/quotations/{quote_id}/pdf` generating pure-Python `fpdf2` quotes with CGST 9% + SGST 9% breakdown & dispatch timeline |
| **24h Template-Aware Follow-ups** | `app/services/followup_service.py` schedules 4-step DB queue (+24h/+12h WA with `requires_template=True` & `template_name` metadata for Kipps Workflow Campaigns, +48h WA template, +72h Voice, +76h Owner Alert) and records honest `SENT` / `SKIPPED` / `FAILED` statuses |
| **CRM Stage & Trust Guardrails** | `LeadStage` state machine (`NEW_LEAD` → `QUALIFIED` → `QUOTATION_SENT` → `NEGOTIATION` → `WON`/`LOST`). Customers cannot self-declare `WON`—payment claims escalate with `Payment Claimed - Verify` until resolved by the owner |
| **Human-in-the-Loop Resolution** | Dashboard **Approve / Mark Won / Mark Lost** controls or WhatsApp `OWNER_PHONE` commands call `resolve_escalation`, notify the customer via WhatsApp, and cancel pending follow-ups on `WON`/`LOST` |
| **Multilingual Customer / English Ops** | Customer replies in **English (`en`)**, **Hindi (`hi`)**, and **Marathi (`mr`)** with `Lang:EN/HI/MR` tags; deterministic English `ConversationSummary` for the owner |
| **Voice Fallback & Outcome Webhook** | Step 3 Voice Fallback trigger (`trigger_voice_call`) + `POST /api/v1/webhooks/kipps/voice-outcome` (`success` vs `missed_call` handling) |

---

## Vertical Scope & Configurability

OpsPilot is built specifically around **Apex Furniture Studio** (B2B wholesale furniture, INR pricing, 18% GST, showroom slots, and furniture entity/synonym matching). Catalogue SKUs, unit prices, stock quantities, bulk thresholds, appointment slots, seeded sample orders, and policy thresholds (`max_auto_discount_pct=10`, `high_value_threshold_inr=100000`, `confidence_escalation_threshold=0.70`) are externalized in [`config/business_config.json`](config/business_config.json) via `BUSINESS_CONFIG_PATH`.

Adapting the catalogue or thresholds for another B2B furniture or wholesale SKU list is a JSON configuration change; adapting to non-catalogue verticals (e.g., healthcare clinics or custom ERP/payment gateways) requires updating `BusinessActionsService`, mock entity keywords, and GST/payment adapters.

---

## Reliability & Credit-Safety Controls

- **Per-Phone Turn Lock:** `run_opspilot_turn` serializes concurrent messages for the same normalized phone number via a thread-safe lock registry.
- **Single-Sync Credit Optimization:** `load_contact` and initial `upsert_contact` pass `sync_remote=False`, keeping each LangGraph turn to **at most 1** remote Kipps CRM webhook POST (`update_stage_and_tags`).
- **Hard Daily Credit Cap:** Live Kipps calls log to `kipps_usage_log` and enforce `KIPPS_MAX_DAILY_LIVE_CALLS` (`CreditLimitExceededError`).
- **Webhook Idempotency:** `processed_messages` prevents duplicate `/ops/process` and `/webhooks/kipps` retries from re-executing actions.
- **Resilient LiteLLM Failover & Timeout:** `LLMClient` enforces `LLM_TIMEOUT_SECONDS` (default `15s`), rotates across provider key pools and `LLM_MODELS`, coerces malformed provider output (`"25"`, `"18%"`, `"₹1,50,000"`), and retries invalid JSON once.

---

## Quick Start

### 1. Install Dependencies & Run Tests (₹0 Mock Mode)
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate | macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
pytest -v
```

### 2. Launch OpsPilot Server & Dashboard
```bash
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```
- **Operations Dashboard:** `http://127.0.0.1:8000/`
- **Swagger / OpenAPI Docs:** `http://127.0.0.1:8000/docs`
- **Health Check:** `http://127.0.0.1:8000/health`

### 3. Optional Live-LLM Smoke Test (0 Kipps Credits)
Set `GEMINI_API_KEY`, `OPENAI_API_KEY`, or `GROQ_API_KEY` in `.env`, then run:
```bash
python scripts/smoke_test_live_llm.py
```

### Additional Guides
- **Kipps.AI & Render Deployment Playbook:** [`docs/kipps_setup_guide.md`](docs/kipps_setup_guide.md)
- **3-Minute Demo Script:** [`docs/demo_script.md`](docs/demo_script.md)
