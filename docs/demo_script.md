# OpsPilot — 3-Minute Live Demo Script

**Theme:** *One continuous story showing how OpsPilot turns WhatsApp conversations into autonomous CRM operations, INR quotations, multilingual support, policy-gated human handoffs, and voice fallbacks.*

**Pre-Demo Checklist (30 seconds before):**
1. Open OpsPilot Dashboard (`http://127.0.0.1:8000/` or your Render URL).
2. Click **Reset** in the top bar for a clean slate, or keep **Seed Demo Data** ready.
3. Open the **WhatsApp Live Simulator** tab (or live WhatsApp connected to Kipps).

---

## Act 1 (0:00 – 0:45) — Bulk Enquiry → GST Quote → Kipps CRM Sync
- **Say:** *"Most bots just answer FAQs. OpsPilot is an Autonomous AI Operations Manager. Watch what happens when a B2B buyer messages us on WhatsApp."*
- **Action (Simulator or WhatsApp):** Click preset **Bulk Quote (25 Chairs)** or send:
  > `"We need 25 ergonomic chairs for our Pune office, budget ₹2,00,000."`
- **Show Judges:**
  1. Grounded WhatsApp reply with exact quote ID (`QT-...`), 8% bulk discount, 18% GST (`₹51,750`), and grand total (`₹3,39,250`).
  2. Click the lead card on the **Pipeline Board** (now in `QUOTATION_SENT`).
  3. Point to the **Lead Inspector**: `Hot Lead`, `Bulk Order`, `Lang:EN` tags, Lead Score `88/100`, Quotation breakdown, and 4 scheduled follow-ups.

---

## Act 2 (0:45 – 1:25) — Multilingual Hindi/Marathi + English Owner Brief
- **Say:** *"Indian SMBs operate across languages, while business owners want one clean English dashboard."*
- **Action:** Click preset **Hindi Enquiry (हिन्दी)** (or **Marathi Enquiry (मराठी)**) and send:
  > `"मुझे ऑफिस के लिए एर्गोनोमिक कुर्सी चाहिए, भाव बताइए"`
- **Show Judges:**
  1. Reply is grounded in real catalogue stock/pricing in **Hindi** (`Lang:HI` tag).
  2. Open the Lead Inspector → **Owner Brief & AI Summary** is automatically synthesized in **English** so the manager never needs to translate regional threads.

---

## Act 3 (1:25 – 2:00) — 18% Discount Policy Guardrail → Human Handoff
- **Say:** *"Autonomous doesn't mean reckless. OpsPilot enforces deterministic policy guardrails."*
- **Action:** Click preset **18% Discount (Escalate)** and send:
  > `"Can you give me 18% discount on 15 motorized standing desks?"`
- **Show Judges:**
  1. Quote is created as `PENDING_APPROVAL` because `18% > 10%` auto-approval limit.
  2. Lead moves to `NEGOTIATION` with `ESCALATED` badge, `Needs Human Review` tag, and `kipps_agent_directives.should_assign_human = true`.
  3. In the Lead Inspector's **Human-in-the-Loop Escalation** banner, type `"Approved 15% custom margin"` and click **Approve (Negotiation)** (or **Mark Won**) to resolve cleanly.

---

## Act 4 (2:00 – 2:45) — Automated Follow-up Chain & Voice Fallback
- **Say:** *"Leads go cold when reps forget to follow up. OpsPilot schedules a 4-step sequence—and auto-cancels it the instant a customer replies or escalates."*
- **Action:** Open **Follow-up Queue & Voice Fallback** tab for Rajesh Mehta (`+919820112233` from Seed Demo Data, or the bulk buyer):
  1. Click **Fast-Forward Next Step** → **Step 1 (+24h WhatsApp Reminder)** executes (`Follow-up Sent (Step 1)`).
  2. Click **Fast-Forward Next Step** → **Step 2 (+48h Stock-Hold Offer)** executes.
  3. Click **Fast-Forward Next Step** → **Step 3 (+72h Kipps Voice Agent Fallback)** triggers (`Voice Fallback Triggered`).
  4. Click **Voice: Success** (or **Voice: Missed Call** on another lead) → `Voice Re-engaged` cancels Step 4 Owner Alert and moves stage to `NEGOTIATION` (whereas `missed_call` escalates to Owner Alert immediately).

---

## Act 5 (2:45 – 3:00) — LangGraph Trace & Horizontal Reusability
- **Action:** Switch to **LangGraph Workflow & Activity** tab.
- **Show Judges:**
  1. Live Mermaid topology of the 10-node LangGraph + per-node execution latency trace (`ms`) in the Lead Inspector.
  2. Point out [`config/business_config.json`](../config/business_config.json): *"Swap this single JSON file and OpsPilot runs any clinic, distributor, or dealership out of the box."*

---

## 30-Second Live-Network Backup Plan
If venue Wi-Fi or an external LLM/Kipps endpoint stalls mid-demo:
1. OpsPilot works offline with `KIPPS_MODE=mock` and `LLM_MODE=mock` at **₹0 cost / 0 credits**.
2. Click **Seed Demo Data** in the header to immediately populate all 4 customer journeys (`Bulk Quote`, `18% Escalation`, `Hindi Lead`, `Won Lead`) and walk through Acts 1–5 live on `http://127.0.0.1:8000/`.
3. The Mermaid diagram automatically falls back to clean text if the Mermaid CDN is unreachable offline.
