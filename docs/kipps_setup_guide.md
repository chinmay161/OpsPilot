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
| `KIPPS_MODE` | `mock` initially, then `live` | Keep `mock` until Kipps REST/webhooks are wired |
| `KIPPS_API_BASE_URL` | `https://backend.kipps.ai` | Verified Kipps.AI OpenAPI v1 base URL |
| `KIPPS_API_KEY` | `<your-kipps-api-key>` | Used in `Authorization: Api-Key <key>` |
| `KIPPS_CRM_SYNC_WEBHOOK_URL` | `(optional)` | Optional secondary webhook; native REST `/api/v1/contacts/contacts/` is primary |
| `KIPPS_FOLLOWUP_WEBHOOK_URL` | `https://backend.kipps.ai/campaign/webhook/<campaign_uuid>/inbound/` | Kipps Workflow Campaign trigger for outbound WhatsApp |
| `KIPPS_VOICE_WEBHOOK_URL` | `https://backend.kipps.ai/campaign/webhook/<campaign_uuid>/inbound/` | Kipps Workflow Campaign trigger for Voice fallback |
| `KIPPS_HANDOFF_WEBHOOK_URL` | `https://backend.kipps.ai/campaign/webhook/<campaign_uuid>/inbound/` | Optional; native REST also tags `Needs Human Review` + sets `assignee` |
| `KIPPS_DEFAULT_ASSIGNEE_ID` | `<member-uuid>` (optional) | Organization member UUID from `/api/v1/contacts/contacts/assignees/` for human escalation |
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
2. Verify your Kipps API key and live organization credit balance at **0 credit cost** via OpsPilot's diagnostic endpoint:
   ```bash
   curl -H "X-OpsPilot-Key: <OPSPILOT_API_KEY>" \
     "https://<your-render-url>/api/v1/kipps/status?verify=true"
   ```
   This calls Kipps's `GET /tenant/organizations/` endpoint (`verify_credentials()`) without logging or consuming daily live credits, returning `kipps_available_credits` and `organization_name`.

3. Bootstrap Kipps custom fields & tags idempotently (and print connected WhatsApp numbers and campaign UUIDs):
   ```bash
   python scripts/bootstrap_kipps_crm.py --dry-run
   python scripts/bootstrap_kipps_crm.py --apply
   ```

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

## 4. Kipps Native Contacts REST Sync & Workflow Campaigns

### A. Native Two-Way Contacts REST API (`/api/v1/contacts/contacts/`)
In `KIPPS_MODE=live`, `LiveKippsClient` syncs directly with Kipps OpenAPI v1 Contacts REST endpoints using `Authorization: Api-Key <KIPPS_API_KEY>`:
- **Read (`get_contact_by_phone`)**: Checks local `contacts_mirror` first; if missing (or `fetch_remote=True`), queries `GET https://backend.kipps.ai/api/v1/contacts/contacts/?search=<phone>&page_size=10` and hydrates `id` (UUID), `tags`, and `custom_fields` locally.
- **Create / Update (`_sync_contact_rest`)**: Sends `ContactCreateUpdateRequest` (`phone_number`, `first_name`, `last_name`, `tags: list[str]`, `source: "WHATSAPP"`, `custom_fields`, optional `assignee`) via `POST /api/v1/contacts/contacts/` or `PATCH /api/v1/contacts/contacts/{uuid}/` (with automatic `?search=` + `PATCH` fallback on duplicate phone `400`/`409`).

| OpsPilot Custom Field | Kipps Type | Description |
| --- | --- | --- |
| `lead_stage` | `single_select` | `NEW_LEAD`, `QUALIFIED`, `QUOTATION_SENT`, `NEGOTIATION`, `WON`, `LOST` |
| `lead_score` | `number` | Integer `0-100` |
| `priority` | `single_select` | `LOW`, `MEDIUM`, `HIGH` |
| `budget_inr` | `number` | Numeric INR budget |
| `interested_product` | `text` | Matched catalogue item |
| `city` | `text` | Customer city |
| `business_name` | `text` | Customer company / studio name |
| `language` | `single_select` | `en`, `hi`, `mr` |
| `next_best_action` | `text` | Recommended next step |
| `owner_brief` | `text` | English summary for sales/owner (populated on handoff) |

> `KIPPS_CRM_SYNC_WEBHOOK_URL` is optional—when configured, OpsPilot also fires a secondary flat webhook payload after the native REST sync. On human escalation (`handoff_to_human`), OpsPilot updates the contact with tag `Needs Human Review`, `custom_fields["owner_brief"]`, and `assignee=KIPPS_DEFAULT_ASSIGNEE_ID` (if set), plus posts to `KIPPS_HANDOFF_WEBHOOK_URL` if configured.

### B. Outbound WhatsApp Follow-Up Campaign (`KIPPS_FOLLOWUP_WEBHOOK_URL`)
1. Create a Kipps Workflow Campaign with **Trigger: Webhook** and copy its inbound URL:
   `https://backend.kipps.ai/campaign/webhook/{campaign_uuid}/inbound/`
2. OpsPilot sends a Kipps-compatible contact object containing `phone_number` (plus `phone`), `first_name`, `last_name`, `name`, `message`, `template_name`, `requires_template`, `lead_stage`, `lead_score`, `budget_inr`, `interested_product`, `owner_brief`, and `tags`.
3. Map `{{webhook.phone_number}}` and `{{webhook.message}}` inside your **Send WhatsApp Message / Template** node.

### C. Outbound Voice Fallback & Post-Call Webhook (`KIPPS_VOICE_WEBHOOK_URL`)
1. Create a Kipps Workflow Campaign with **Trigger: Webhook** (`https://backend.kipps.ai/campaign/webhook/{campaign_uuid}/inbound/`) -> **Node: Outbound Phone Call (Voice Agent)**.
2. Map recipient `{{webhook.phone_number}}` and pass `{{webhook.customer_name}}`, `{{webhook.language}}`, `{{webhook.product}}`, and `{{webhook.quote_id}}` into the Voice Agent variables.
3. Configure the Kipps Voice Agent **Post-Call Webhook** to call back into OpsPilot using the verified `PhoneCall` contract:
   - **URL:** `POST https://<your-render-url>/api/v1/webhooks/kipps/voice-outcome`
   - **Header:** `X-OpsPilot-Key: <OPSPILOT_API_KEY>`
   - **Kipps `PhoneCall` Payload Fields:**
     - Phone: `end_user_number` or `to_phone_number` (fallback `phone`, `to`, `contact_phone`)
     - Status (`call_end_status`): `"completed"` (re-engaged -> `NEGOTIATION`), `"no answer"` / `"cut mid ring"` / `"voicemail"` / `"answered but did not speak"` / `"failed"` (unanswered -> `Voice Unanswered` + owner escalation), or `"started"` (acknowledged safely with `status="ignored"`)
     - Transcript: `call_transcript` (fallback `transcript`, `summary`)
     - Call ID: `room_name` (fallback `call_id`, `id`)

---

## 5. 1,000-Credit Budget Guardrails

1. **Develop & test in mock mode (`KIPPS_MODE=mock`, `LLM_MODE=mock`):** All 4 pytest suites run locally at **0 credits** and **₹0 LLM cost**.
2. **Single-sync optimization per turn:** LangGraph passes `sync_remote=False` on `load_contact` and initial `upsert_contact` in `crm_update`, consolidating each turn into **at most 1** remote CRM webhook POST (`update_stage_and_tags`).
3. **Hard daily UTC cap (`KIPPS_MAX_DAILY_LIVE_CALLS=50`):** Every live webhook call logs to `kipps_usage_log` and raises `CreditLimitExceededError` before issuing HTTP requests once the daily cap is hit.
4. **Voice safety switch (`KIPPS_VOICE_ENABLED=false`):** Prevents outbound voice call workflows from firing until explicitly enabled for live demos.
5. **BYOK LLM routing:** OpsPilot runs LangGraph's 2-call pipeline directly through LiteLLM using your `GEMINI_API_KEY` / `OPENAI_API_KEY`, keeping Kipps LLM credit consumption minimal.
6. **Zero-credit diagnostics & demo fast-forward:** Use `GET /api/v1/kipps/status?verify=true` for credential verification and run `POST /api/v1/demo/fast-forward/{phone}` in `KIPPS_MODE=mock` for rehearsal walkthroughs.
