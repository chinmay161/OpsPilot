# OpsPilot — Autonomous AI Operations Manager

**OpsPilot** is an **Autonomous AI Operations Manager, not a chatbot** — built on FastAPI, a 10-node stateful LangGraph workflow, LiteLLM multi-provider failover, and Kipps.AI. It qualifies inbound WhatsApp leads in English, Hindi, and Marathi, executes deterministic INR business actions (inventory lookup, GST quotations, appointments, orders, UPI links), syncs Kipps CRM stages/tags, runs multi-step WhatsApp → Voice fallback campaigns, and escalates policy exceptions to human owners with structured English briefs.

---

## End-to-End Architecture

```text
Customer (WhatsApp: EN / HI / MR)
        │
        ▼
Kipps.AI WhatsApp Agent (BYOK)
  │  └─ Calls API Function: POST /api/v1/ops/process
  ▼
FastAPI + 10-Node LangGraph Engine (OpsPilot)
  ├─ 1. Idempotency + Cancel Pending Follow-ups (Postgres / SQLite)
  ├─ 2. LLM Call 1 (LiteLLM Failover): Language, Intent, Entities, Score
  ├─ 3. Deterministic Business Actions: Inventory, GST Quote, Booking, Order, UPI
  ├─ 4. Deterministic CRM + Policy Guardrails (<=10% discount, >=0.70 confidence)
  ├─ 5. Escalation Handoff OR 4-Step Follow-up Sequence (24h WA -> 48h WA -> 72h Voice -> 76h Owner)
  └─ 6. LLM Call 2: Grounded WhatsApp Reply in Customer Language + English Owner Summary
        │
        ├──► Returns reply_text + kipps_agent_directives (tags, human assign, owner brief)
        ├──► Kipps CRM Sync Webhook (1 consolidated sync per turn)
        ├──► Kipps Outbound Follow-up / Voice Fallback Webhooks
        └──► OpsPilot SaaS Dashboard (GET /) for Live Pipeline, Trace & Owner Resolution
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

## Judging Criteria Alignment

| Criterion | Implementation in OpsPilot |
| --- | --- |
| **Kipps Contacts** | `app/integrations/kipps_client.py` (`MockKippsClient`, `LiveKippsClient`, `ContactMirror` table) |
| **WhatsApp AI Agent** | `POST /api/v1/ops/process` + `POST /api/v1/webhooks/kipps` returning `reply_text` & `kipps_agent_directives` |
| **Min 3 Automated Steps** | 10-node LangGraph (`receive_message` → `load_contact` → `analyze_and_qualify` → `execute_business_action` → `crm_update` → `schedule_followups` / `handle_escalation` → `generate_summary` → `compose_reply` → `persist_and_send`) |
| **AI Action (Real Operations)** | `app/services/business_actions.py` (`lookup_inventory`, `generate_quotation` w/ 18% GST, `book_appointment`, `lookup_order`, `generate_payment_link`) |
| **Automated Follow-ups** | `app/services/followup_service.py` (4-step sequence: +24h/+12h WhatsApp, +48h WhatsApp, +72h Voice, +76h Owner Alert + auto-cancel on reply/escalation) |
| **CRM Stage Change** | Non-regressive `LeadStage` state machine (`NEW_LEAD` → `QUALIFIED` → `QUOTATION_SENT` → `NEGOTIATION` → `WON`) + semantic tags |
| **Workflow Depth & Decision Logic** | Deterministic post-LLM guardrails (`confidence < 0.70`, `discount_pct > 10%`, high-value `>= ₹1,00,000`, explicit human requests) |
| **Human Handoff** | `handle_escalation` → `kipps_client.handoff_to_human` + `kipps_agent_directives.should_assign_human=True` + Dashboard Owner Resolution (`POST /api/v1/conversations/{phone}/resolve`) |
| **Feasibility & Horizontal Reusability** | Swappable `config/business_config.json` drives catalogue, thresholds, slots, and seeded orders with zero code changes |
| **Originality & UX** | Built-in SaaS Operations Dashboard (`app/static/`) with Kanban pipeline, Follow-up Fast-Forwarder, Live Simulator, and LangGraph Trace |
| **Indian Language Bonus** | Native **English (`en`)**, **Hindi (`hi`)**, and **Marathi (`mr`)** replies with `Lang:EN/HI/MR` CRM tags and English `ConversationSummary` |
| **Voice Agent Bonus** | Step 3 Voice Fallback trigger (`trigger_voice_call`) + `POST /api/v1/webhooks/kipps/voice-outcome` (`success` vs `missed_call` handling) |

---

## Industry-Agnostic Configuration

OpsPilot separates business domain data from orchestration logic. Everything specific to **Apex Furniture Studio (Pune)** lives in [`config/business_config.json`](config/business_config.json):
- `catalogue`: SKUs, INR unit prices, stock quantities, bulk thresholds, and lead times
- `max_auto_discount_pct` (`10`), `high_value_threshold_inr` (`100000`), `confidence_escalation_threshold` (`0.70`)
- `appointment_slots` and `sample_orders`

Point `BUSINESS_CONFIG_PATH` at any other SMB JSON file (e.g., medical clinic, industrial equipment supplier, auto dealership) to deploy OpsPilot for a new vertical immediately.

---

## Credit-Safety & Reliability Engineering

- **Single-Sync Credit Optimization:** `load_contact` and initial `upsert_contact` in `crm_update` pass `sync_remote=False`, consolidating each LangGraph turn into **at most 1** remote Kipps CRM webhook POST (`update_stage_and_tags`).
- **Hard Daily Credit Cap:** Every live Kipps webhook logs to `kipps_usage_log` and enforces `KIPPS_MAX_DAILY_LIVE_CALLS` (`CreditLimitExceededError`) before sending HTTP traffic.
- **Webhook Idempotency:** `processed_messages` prevents duplicate webhook retries from re-executing actions or sending duplicate WhatsApp replies.
- **Exact INR Decimal Math:** `BusinessActionsService` computes discounts, taxable totals, and 18% GST with `Decimal` (`ROUND_HALF_UP`).
- **Resilient LiteLLM Failover:** `LLMClient` falls back across `LLM_MODELS` (e.g. Gemini → OpenAI), extracts JSON from markdown fences/prose, coerces provider formatting quirks (`₹1,50,000`, `"Bulk Purchase"`, `94` → `0.94`), and retries invalid JSON once.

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
- **3-Minute Hackathon Demo Script:** [`docs/demo_script.md`](docs/demo_script.md)
