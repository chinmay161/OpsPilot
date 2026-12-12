# OpsPilot — Kipps.AI & Render Production Setup Playbook

This guide walks through deploying OpsPilot to **Render** with **Neon Postgres**, connecting **Kipps.AI** via BYOK + Webhook Triggers, and staying strictly within a **1,000-credit Kipps budget**.

---

## 1. Neon Postgres + Render Deployment

### A. Create Neon Postgres Database
1. Create a free-tier project in [Neon](https://neon.tech) and copy the pooled connection string (`postgresql://user:pass@ep-...neon.tech/neondb?sslmode=require`).
2. Note: OpsPilot automatically rewrites `postgres://` to `postgresql://` for SQLAlchemy 2.0 compatibility.

### B. Deploy Web Service on Render
1. Push your repository and create a new **Web Service** on Render using [`render.yaml`](../render.yaml):
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
   - **Health Check Path:** `/health`
2. Configure the following **Environment Variables** in the Render dashboard:

| Variable | Recommended Value | Notes |
| --- | --- | --- |
| `APP_ENV` | `production` | Runtime environment |
| `DATABASE_URL` | `postgresql://...` | Neon Postgres connection string |
| `OPSPILOT_API_KEY` | `<strong-random-secret>` | Protects all `/api/v1/*` routes (`X-OpsPilot-Key` or `Bearer`) |
| `CORS_ORIGINS` | `*` (or dashboard origin) | Comma-separated allowed CORS origins |
| `KIPPS_MODE` | `mock` initially, then `live` | Keep `mock` until Kipps webhooks are wired |
| `KIPPS_API_BASE_URL` | `https://api.kipps.ai` | Kipps API base URL |
| `KIPPS_API_KEY` | `<your-kipps-api-key>` | Used in `Authorization: Api-Key <key>` |
| `KIPPS_CRM_SYNC_WEBHOOK_URL` | `<kipps-crm-webhook-url>` | Kipps Workflow Webhook Trigger for CRM sync |
| `KIPPS_FOLLOWUP_WEBHOOK_URL` | `<kipps-wa-webhook-url>` | Kipps Workflow Webhook Trigger for outbound WhatsApp |
| `KIPPS_VOICE_WEBHOOK_URL` | `<kipps-voice-webhook-url>` | Kipps Workflow Webhook Trigger for Voice fallback |
| `KIPPS_HANDOFF_WEBHOOK_URL` | `<kipps-handoff-webhook-url>` | Optional; falls back to `KIPPS_CRM_SYNC_WEBHOOK_URL` |
| `KIPPS_VOICE_ENABLED` | `false` (set `true` for live voice) | Guardrail preventing accidental voice credit burn |
| `KIPPS_MAX_DAILY_LIVE_CALLS` | `50` | Hard UTC daily cap enforced in Postgres (`kipps_usage_log`) |
| `LLM_MODE` | `live` (or `mock` for dry-run) | Uses LiteLLM failover directly with your own keys |
| `LLM_MODELS` | `gemini/gemini-2.5-flash,openai/gpt-4o-mini` | Ordered failover chain |
| `GEMINI_API_KEY` | `<your-gemini-key>` | Primary BYOK LLM key |
| `OPENAI_API_KEY` | `<your-openai-key>` | Secondary failover LLM key |
| `GROQ_API_KEY` | `<optional-groq-key>` | Optional fast fallback |

### C. Verify Health & UptimeRobot Keep-Alive
1. Verify public health check:
   ```bash
   curl https://<your-render-url>/health
   ```
   Expected response (`HTTP 200`):
   ```json
   {
     "status": "ok",
     "business": "Apex Furniture Studio",
     "kipps_mode": "live",
     "llm_mode": "live",
     "voice_enabled": false
   }
   ```
2. Add a free **UptimeRobot** HTTP(s) monitor pinging `GET https://<your-render-url>/health` every **10 minutes** so Render's free instance stays warm and never drops inbound webhooks due to cold-start timeouts.

---

## 2. Kipps BYOK & 0-Credit Credential Check

1. In the **Kipps.AI Dashboard -> Settings -> LLM / BYOK**, attach your own **Gemini** or **OpenAI** API key so Kipps WhatsApp/Voice turns do not consume Kipps platform LLM credits.
2. Verify your Kipps API key at **0 credit cost** via OpsPilot's diagnostic endpoint:
   ```bash
   curl -H "X-OpsPilot-Key: <OPSPILOT_API_KEY>" \
     "https://<your-render-url>/api/v1/kipps/status?verify=true"
   ```
   This calls Kipps's `/tenant/credential-test/` endpoint (`verify_credentials()`) without logging or consuming daily live credits.

---

## 3. Kipps WhatsApp AI Agent Setup

### A. Agent System Prompt
Paste the following concise system prompt into your Kipps WhatsApp AI Agent:

```text
You are the WhatsApp Assistant for Apex Furniture Studio.
For EVERY incoming customer message, you MUST immediately call the `opspilot_process` API Function with the customer's phone, sender_name, and message text. Do not answer pricing, stock, order, or discount questions from memory.

After `opspilot_process` returns:
1. Send `reply_text` verbatim to the customer in their language (English, Hindi, or Marathi). Do not alter INR amounts, GST figures, quote IDs, or links.
2. Apply every tag in `kipps_agent_directives.tags_to_apply` using the built-in "Tag Contact" action.
3. If `kipps_agent_directives.should_assign_human` is true:
   - Trigger "Assign to Human Agent".
   - Trigger "Send WhatsApp Notification" to the business owner with `kipps_agent_directives.owner_notification_text`.
```

### B. Kipps API Function Schema (`opspilot_process`)
- **Method & URL:** `POST https://<your-render-url>/api/v1/ops/process`
- **Headers:**
  - `Content-Type: application/json`
  - `X-OpsPilot-Key: <OPSPILOT_API_KEY>`
- **JSON Request Body Schema:**
  ```json
  {
    "phone": "{{contact.phone}}",
    "sender_name": "{{contact.name}}",
    "text": "{{message.text}}",
    "message_id": "{{message.id}}",
    "channel": "whatsapp"
  }
  ```
  > Note: `message_id` and `timestamp` are optional on `/api/v1/ops/process`—OpsPilot auto-generates them if Kipps omits them. Keep `send_via_kipps` omitted (`false`) when the Kipps AI Agent sends `reply_text` directly.

---

## 4. Kipps Workflow Campaigns (Webhook Triggers)

### A. CRM Sync Webhook (`KIPPS_CRM_SYNC_WEBHOOK_URL`)
Create a Kipps Workflow with **Trigger: Webhook** (using `Authorization: Api-Key <KIPPS_API_KEY>`) and map the flat JSON fields emitted by OpsPilot to Kipps Contact fields / Custom Fields:

| OpsPilot JSON Field | Kipps Target Field | Description |
| --- | --- | --- |
| `phone` | `Contact Phone` | Normalized E.164 key (e.g., `+919876543210`) |
| `name` | `Contact Name` | Customer full name |
| `lead_stage` | `Custom Field: lead_stage` | `NEW_LEAD`, `QUALIFIED`, `QUOTATION_SENT`, `NEGOTIATION`, `WON`, `LOST` |
| `lead_score` | `Custom Field: lead_score` | Integer `0-100` |
| `budget_inr` | `Custom Field: budget_inr` | Numeric INR budget |
| `interested_product` | `Custom Field: interested_product` | Matched catalogue item |
| `tags_csv` | `Custom Field: tags_csv` / Tags | Comma-separated tags (e.g., `Hot Lead, Bulk Order, Lang:EN`) |
| `owner_brief` | `Custom Field: owner_brief` | English summary for sales/owner (populated on handoff) |

> If you configure a dedicated `KIPPS_HANDOFF_WEBHOOK_URL`, OpsPilot posts `event_type="human_handoff"` payloads there; otherwise it falls back to `KIPPS_CRM_SYNC_WEBHOOK_URL`.

### B. Outbound WhatsApp Follow-Up Webhook (`KIPPS_FOLLOWUP_WEBHOOK_URL`)
1. Create a Kipps Workflow with **Trigger: Webhook** -> **Node: Send WhatsApp Message / Template**.
2. Map:
   - Recipient: `{{webhook.phone}}`
   - Message body / template parameter: `{{webhook.message}}`
   - Contact name: `{{webhook.contact_name}}`

### C. Outbound Voice Fallback & Post-Call Webhook (`KIPPS_VOICE_WEBHOOK_URL`)
1. Create a Kipps Workflow with **Trigger: Webhook** -> **Node: Outbound Phone Call (Voice Agent)**.
2. Map recipient `{{webhook.phone}}` and pass `{{webhook.customer_name}}`, `{{webhook.language}}`, `{{webhook.product}}`, and `{{webhook.quote_id}}` into the Voice Agent variables.
3. Configure the Kipps Voice Agent **Post-Call Webhook** to call back into OpsPilot:
   - **URL:** `POST https://<your-render-url>/api/v1/webhooks/kipps/voice-outcome`
   - **Header:** `X-OpsPilot-Key: <OPSPILOT_API_KEY>`
   - **Payload:** `phone`, `outcome` (`success`, `missed_call`, `call_cut`, `voicemail`, `picked_unanswered`, `failed`), `transcript`, `call_id`.

---

## 5. 1,000-Credit Budget Guardrails

1. **Develop & test in mock mode (`KIPPS_MODE=mock`, `LLM_MODE=mock`):** All 4 pytest suites run locally at **0 credits** and **₹0 LLM cost**.
2. **Single-sync optimization per turn:** LangGraph passes `sync_remote=False` on `load_contact` and initial `upsert_contact` in `crm_update`, consolidating each turn into **at most 1** remote CRM webhook POST (`update_stage_and_tags`).
3. **Hard daily UTC cap (`KIPPS_MAX_DAILY_LIVE_CALLS=50`):** Every live webhook call logs to `kipps_usage_log` and raises `CreditLimitExceededError` before issuing HTTP requests once the daily cap is hit.
4. **Voice safety switch (`KIPPS_VOICE_ENABLED=false`):** Prevents outbound voice call workflows from firing until explicitly enabled for live demos.
5. **BYOK LLM routing:** OpsPilot runs LangGraph's 2-call pipeline directly through LiteLLM using your `GEMINI_API_KEY` / `OPENAI_API_KEY`, keeping Kipps LLM credit consumption minimal.
6. **Zero-credit diagnostics & demo fast-forward:** Use `GET /api/v1/kipps/status?verify=true` for credential verification and run `POST /api/v1/demo/fast-forward/{phone}` in `KIPPS_MODE=mock` for rehearsal walkthroughs.
