/* OpsPilot SaaS Operations Dashboard */

const STAGES = [
  "NEW_LEAD",
  "QUALIFIED",
  "QUOTATION_SENT",
  "NEGOTIATION",
  "WON",
  "LOST",
];

const SIM_PRESETS = {
  bulk: {
    phone: "+919876543210",
    name: "Vikram Desai",
    text: "We need 25 ergonomic chairs for our Pune office, budget ₹2,00,000.",
  },
  discount: {
    phone: "+919822012345",
    name: "Ananya Joshi",
    text: "Can you give me 18% discount on 15 motorized standing desks?",
  },
  hindi: {
    phone: "+919820011122",
    name: "Suresh Verma",
    text: "मुझे ऑफिस के लिए एर्गोनोमिक कुर्सी चाहिए, भाव बताइए",
  },
  marathi: {
    phone: "+919820033344",
    name: "Sneha Patil",
    text: "मला एर्गोनोमिक खुर्ची बद्दल माहिती पाहिजे, दर किती आहे?",
  },
  appointment: {
    phone: "+919765077889",
    name: "Karan Malhotra",
    text: "Please book a showroom visit for 2026-12-12 11:00 IST.",
  },
  order: {
    phone: "+919823011223",
    name: "Ritu Kapoor",
    text: "Where is my order AFS-ORD-1001?",
  },
};

const state = {
  overview: null,
  selectedPhone: null,
  selectedDetail: null,
  mermaidText: null,
  activeTab: "pipeline",
};

const API_KEY_STORAGE = "opspilot_api_key";

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function formatInr(val) {
  if (val === null || val === undefined || val === "") return "--";
  const num = Number(val);
  if (Number.isNaN(num)) return String(val);
  return "₹" + num.toLocaleString("en-IN", { maximumFractionDigits: 2 });
}

function formatTime(iso) {
  if (!iso) return "--";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  return dt.toLocaleString("en-IN", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function showToast(message, type = "ok") {
  const toast = document.getElementById("toast");
  toast.textContent = message;
  toast.className = `toast toast-${type}`;
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => {
    toast.classList.add("hidden");
  }, 4500);
}

function getApiKey() {
  return sessionStorage.getItem(API_KEY_STORAGE) || "";
}

function openApiKeyModal() {
  const modal = document.getElementById("api-key-modal");
  const input = document.getElementById("api-key-input");
  input.value = getApiKey();
  modal.classList.remove("hidden");
  input.focus();
}

function closeApiKeyModal() {
  document.getElementById("api-key-modal").classList.add("hidden");
}

async function apiFetch(url, options = {}) {
  const headers = new Headers(options.headers || {});
  if (!headers.has("Content-Type") && options.body) {
    headers.set("Content-Type", "application/json");
  }
  const key = getApiKey();
  if (key) {
    headers.set("X-OpsPilot-Key", key);
  }
  const resp = await fetch(url, { ...options, headers });
  if (resp.status === 401) {
    openApiKeyModal();
    throw new Error("API key required or invalid (HTTP 401)");
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.detail || `Request failed (${resp.status})`);
  }
  return data;
}

function stageBadgeClass(stage) {
  switch (stage) {
    case "WON":
      return "badge-emerald";
    case "NEGOTIATION":
      return "badge-amber";
    case "QUOTATION_SENT":
    case "QUALIFIED":
      return "badge-indigo";
    case "LOST":
      return "badge-rose";
    default:
      return "badge-neutral";
  }
}

function formatDuration(seconds) {
  if (seconds === null || seconds === undefined || Number.isNaN(Number(seconds))) return "—";
  const total = Math.max(0, Math.round(Number(seconds)));
  if (total < 60) return `${total}s`;
  const mins = Math.floor(total / 60);
  const secs = total % 60;
  return secs > 0 ? `${mins}m ${secs}s` : `${mins}m`;
}

function renderHeaderAndKpis(overview) {
  const { business, system, kpis, catalog_status: catalogStatus, metrics } = overview;
  document.getElementById("business-name-pill").textContent = business.name;
  document.getElementById("business-meta").textContent = `${business.industry} • ${business.city} • Currency: ${business.currency}`;

  const kippsPill = document.getElementById("kipps-mode-pill");
  kippsPill.textContent = system.kipps_mode === "live" ? "Kipps Live" : "Sandbox Mode";
  kippsPill.className = `pill ${system.kipps_mode === "live" ? "pill-emerald" : "pill-neutral"}`;

  const llmPill = document.getElementById("llm-mode-pill");
  llmPill.textContent = "AI Ready";
  llmPill.className = `pill ${system.llm_mode === "live" ? "pill-indigo" : "pill-neutral"}`;

  const catalogPill = document.getElementById("catalog-source-pill");
  if (catalogPill && catalogStatus) {
    const isSheet = catalogStatus.source === "google_sheet";
    catalogPill.textContent = isSheet
      ? `Sheet Live (${catalogStatus.sku_count ?? 0})`
      : `Local JSON (${catalogStatus.sku_count ?? 0})`;
    catalogPill.className = `pill ${isSheet ? "pill-emerald" : "pill-neutral"}`;
    catalogPill.title = catalogStatus.last_error
      ? `Fallback active — last error: ${catalogStatus.last_error}`
      : `Last synced: ${catalogStatus.last_synced_at ? formatTime(catalogStatus.last_synced_at) : "local"} (TTL ${catalogStatus.cache_ttl_seconds}s)`;
  }

  document.getElementById("credits-pill").textContent = `Live Quota: ${system.kipps_live_calls_today} / ${system.kipps_daily_cap}`;

  document.getElementById("kpi-total-leads").textContent = kpis.total_leads;
  document.getElementById("kpi-qualified-leads").textContent = kpis.qualified_leads;
  document.getElementById("kpi-won-leads").textContent = kpis.won_leads;
  document.getElementById("kpi-pending-followups").textContent = kpis.pending_followups;
  document.getElementById("kpi-escalations").textContent = kpis.escalations;
  document.getElementById("kpi-ai-resolved").textContent = kpis.ai_resolved;
  document.getElementById("kpi-conversion-rate").textContent = `${kpis.conversion_rate_pct.toFixed(1)}%`;
  document.getElementById("kpi-pipeline-value").textContent = `Pipeline: ${formatInr(kpis.pipeline_value_inr)}`;

  // Live Operations Metrics Strip
  if (metrics) {
    const ttqEl = document.getElementById("metric-ttq");
    if (ttqEl) ttqEl.textContent = formatDuration(metrics.median_time_to_quote_seconds);

    const q = metrics.quotes_sent || {};
    const qTotalEl = document.getElementById("metric-quotes-total");
    const qSubEl = document.getElementById("metric-quotes-sub");
    if (qTotalEl) qTotalEl.textContent = q.total ?? 0;
    if (qSubEl) {
      qSubEl.textContent = `${q.issued ?? 0} issued • ${q.pending_approval ?? 0} pending • ${q.paid ?? 0} paid • ${formatInr(q.total_quoted_inr ?? 0)}`;
    }

    const rec = metrics.followup_recovery || {};
    const recRateEl = document.getElementById("metric-recovery-rate");
    const recSubEl = document.getElementById("metric-recovery-sub");
    if (recRateEl) {
      recRateEl.textContent =
        rec.recovery_rate_pct === null || rec.recovery_rate_pct === undefined
          ? "—"
          : `${Number(rec.recovery_rate_pct).toFixed(1)}%`;
    }
    if (recSubEl) {
      recSubEl.textContent = `${rec.recovered_contacts ?? 0} / ${rec.followed_up_contacts ?? 0} followed-up contacts`;
    }

    const cost = metrics.cost_per_conversation || {};
    const costValEl = document.getElementById("metric-cost-convo");
    const costSubEl = document.getElementById("metric-cost-sub");
    if (costValEl) {
      costValEl.textContent = `₹${Number(cost.estimated_inr_per_convo ?? 0).toFixed(2)} • ${Number(cost.estimated_kipps_credits_per_convo ?? 0).toFixed(2)} cr`;
    }
    if (costSubEl) {
      const apiPart =
        Number(cost.live_api_calls_per_convo ?? 0) > 0
          ? ` • ${Number(cost.live_api_calls_per_convo).toFixed(2)} API calls/convo`
          : "";
      costSubEl.textContent = `Avg ${Number(cost.avg_turns_per_conversation ?? 0).toFixed(2)} turns • est. 0.35 cr/turn (${cost.total_ai_turns ?? 0} AI turns)${apiPart}`;
    }
  }
}

function renderPipeline(overview) {
  const emptyEl = document.getElementById("empty-state");
  const boardEl = document.getElementById("pipeline-board");

  if (!overview.leads || overview.leads.length === 0) {
    emptyEl.classList.remove("hidden");
    boardEl.classList.add("hidden");
    boardEl.innerHTML = "";
    return;
  }

  emptyEl.classList.add("hidden");
  boardEl.classList.remove("hidden");

  boardEl.innerHTML = STAGES.map((stage) => {
    const cards = overview.pipeline[stage] || [];
    const cardsHtml = cards.length
      ? cards
          .map((lead) => {
            const isSelected = state.selectedPhone === lead.phone;
            const tagsHtml = (lead.tags || [])
              .slice(0, 4)
              .map((t) => `<span class="tag-chip">${escapeHtml(t)}</span>`)
              .join("");
            return `
              <div class="lead-card ${isSelected ? "selected" : ""}" data-phone="${escapeHtml(lead.phone)}">
                <div class="lead-card-top">
                  <div>
                    <div class="lead-name">${escapeHtml(lead.name)}</div>
                    <div class="lead-phone">${escapeHtml(lead.phone)}</div>
                  </div>
                  <span class="badge badge-indigo">Score ${lead.lead_score}</span>
                </div>
                <div class="lead-meta-row">
                  <span class="badge badge-neutral">${escapeHtml((lead.language || "en").toUpperCase())}</span>
                  ${lead.budget_inr ? `<span class="badge badge-emerald tabular">${formatInr(lead.budget_inr)}</span>` : ""}
                  ${lead.escalated ? `<span class="badge badge-rose">ESCALATED</span>` : ""}
                </div>
                ${tagsHtml ? `<div class="tag-row">${tagsHtml}</div>` : ""}
              </div>
            `;
          })
          .join("")
      : `<div class="muted" style="font-size:11.5px;padding:6px 2px;">No leads</div>`;

    return `
      <div class="stage-col">
        <div class="stage-col-header">
          <span>${stage.replaceAll("_", " ")}</span>
          <span class="badge badge-neutral">${cards.length}</span>
        </div>
        ${cardsHtml}
      </div>
    `;
  }).join("");

  boardEl.querySelectorAll(".lead-card").forEach((el) => {
    el.addEventListener("click", () => selectLead(el.dataset.phone));
  });
}

function renderFollowups(overview) {
  const listEl = document.getElementById("followups-list");
  const items = overview.followups || [];
  if (!items.length) {
    listEl.innerHTML = `<div class="muted">No follow-ups scheduled yet.</div>`;
    return;
  }

  listEl.innerHTML = items
    .map((fu) => {
      const isPending = fu.status === "PENDING";
      const statusBadge =
        fu.status === "PENDING"
          ? "badge-indigo"
          : fu.status === "ESCALATED"
          ? "badge-rose"
          : fu.status === "CANCELLED"
          ? "badge-neutral"
          : "badge-emerald";

      const ds = (fu.delivery_status || "").toUpperCase();
      const deliveryBadgeClass =
        ds === "READ" || ds === "REPLIED"
          ? "badge-emerald"
          : ds === "DELIVERED"
          ? "badge-indigo"
          : ds === "FAILED"
          ? "badge-rose"
          : "badge-neutral";
      const deliveryTitleParts = [];
      if (fu.delivered_at) deliveryTitleParts.push(`Delivered: ${formatTime(fu.delivered_at)}`);
      if (fu.read_at) deliveryTitleParts.push(`Read: ${formatTime(fu.read_at)}`);
      if (fu.replied_at) deliveryTitleParts.push(`Replied: ${formatTime(fu.replied_at)}`);
      const deliveryPill = ds
        ? `<span class="badge ${deliveryBadgeClass} delivery-pill" title="${escapeHtml(deliveryTitleParts.join(" | ") || `Delivery status: ${ds}`)}">${escapeHtml(ds)}</span>`
        : "";
      const stepLabel =
        fu.template_name === "opspilot_silent_buyer_nudge"
          ? `Silent Nudge • ${escapeHtml(fu.channel)}`
          : fu.template_name === "opspilot_delivery_failure_fallback"
          ? `Failure Fallback • ${escapeHtml(fu.channel)}`
          : `Step ${fu.step_number} • ${escapeHtml(fu.channel)}`;

      let preview = fu.message_template;
      if (fu.channel === "VOICE") {
        try {
          const parsed = JSON.parse(fu.message_template);
          preview = `Voice Script (${(parsed.language || "en").toUpperCase()}): ${parsed.product || parsed.reason || "Enquiry"} ${parsed.quote_id ? `• Quote ${parsed.quote_id}` : ""}`;
        } catch {
          preview = fu.message_template;
        }
      }

      const controls = isPending
        ? `
          <div class="fu-actions">
            <button class="btn btn-primary btn-sm" data-ff-phone="${escapeHtml(fu.phone)}" type="button">Fast-Forward Next Step</button>
            ${
              fu.channel === "VOICE"
                ? `
                  <button class="btn btn-emerald btn-sm" data-voice-phone="${escapeHtml(fu.phone)}" data-voice-outcome="success" type="button">Voice: Success</button>
                  <button class="btn btn-amber btn-sm" data-voice-phone="${escapeHtml(fu.phone)}" data-voice-outcome="missed_call" type="button">Voice: Missed Call</button>
                `
                : ""
            }
          </div>
        `
        : "";

      return `
        <div class="fu-card">
          <div class="fu-top">
            <div>
              <strong>${escapeHtml(fu.contact_name || fu.phone)}</strong>
              <span class="muted">(${escapeHtml(fu.phone)})</span>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
              <span class="badge badge-neutral">${stepLabel}</span>
              ${deliveryPill}
              <span class="badge ${statusBadge}">${escapeHtml(fu.status)}</span>
              <span class="muted tabular">${formatTime(fu.scheduled_for)}</span>
            </div>
          </div>
          <div class="fu-msg">${escapeHtml(preview)}</div>
          ${controls}
        </div>
      `;
    })
    .join("");

  listEl.querySelectorAll("[data-ff-phone]").forEach((btn) => {
    btn.addEventListener("click", () => runFastForward(btn.dataset.ffPhone));
  });
  listEl.querySelectorAll("[data-voice-phone]").forEach((btn) => {
    btn.addEventListener("click", () =>
      triggerVoiceOutcome(btn.dataset.voicePhone, btn.dataset.voiceOutcome)
    );
  });
}

function renderActivityAndOutbox(overview) {
  const actEl = document.getElementById("activity-list");
  const outEl = document.getElementById("outbox-list");

  const acts = overview.recent_activity || [];
  actEl.innerHTML = acts.length
    ? acts
        .map(
          (a) => `
          <div class="activity-item">
            <div style="display:flex;justify-content:space-between;gap:8px;">
              <strong>${escapeHtml(a.title)}</strong>
              <span class="muted tabular">${formatTime(a.timestamp)}</span>
            </div>
            <div class="muted">${escapeHtml(a.detail)}</div>
          </div>`
        )
        .join("")
    : `<div class="muted">No recent activity recorded.</div>`;

  const outbox = overview.outbox || [];
  outEl.innerHTML = outbox.length
    ? outbox
        .map(
          (o) => `
          <div class="activity-item">
            <div style="display:flex;justify-content:space-between;gap:8px;">
              <strong>${escapeHtml((o.channel || "outbound").toUpperCase())} → ${escapeHtml(o.phone)}</strong>
              <span class="badge badge-neutral">${escapeHtml(o.status || "")}</span>
            </div>
            <div class="muted">${escapeHtml(o.text || JSON.stringify(o.summary || o.script_context || ""))}</div>
          </div>`
        )
        .join("")
    : `<div class="muted">Outbox is empty (or running in live mode).</div>`;
}

function renderInspector(detail) {
  const emptyEl = document.getElementById("inspector-empty");
  const contentEl = document.getElementById("inspector-content");

  if (!detail || !detail.contact) {
    emptyEl.classList.remove("hidden");
    contentEl.classList.add("hidden");
    contentEl.innerHTML = "";
    return;
  }

  emptyEl.classList.add("hidden");
  contentEl.classList.remove("hidden");

  const c = detail.contact;
  const summary = detail.summary || {};
  const pendingCount = (detail.followups || []).filter((f) => f.status === "PENDING").length;
  const tagsHtml = (c.tags || [])
    .map((t) => `<span class="tag-chip">${escapeHtml(t)}</span>`)
    .join("");

  const paymentGateHtml = `
    <div class="payment-gate">
      <label class="verify-gate-label">
        <input id="verify-payment-checkbox" type="checkbox" />
        <span>Payment received &amp; verified (required for WON)</span>
      </label>
      <input id="payment-ref-input" type="text" placeholder="Optional UTR / payment reference..." />
    </div>
  `;

  const counterOfferHtml = `
    <div class="counter-offer-row">
      <input id="counter-discount-input" type="number" min="0" max="50" step="0.5" placeholder="Counter %" />
      <button id="btn-resolve-counter" class="btn btn-primary btn-sm" type="button">Send Counter-Offer</button>
    </div>
  `;

  const escalationBanner = detail.escalated
    ? `
      <div class="escalation-box">
        <h4>Human-in-the-Loop Escalation Active</h4>
        <div class="muted">${escapeHtml(summary.owner_brief || "Customer request requires owner review.")}</div>
        <input id="resolve-note-input" type="text" style="margin-top:8px;" value="" placeholder="Enter resolution note (optional)..." />
        ${counterOfferHtml}
        ${paymentGateHtml}
        <div class="escalation-actions">
          <button id="btn-resolve-neg" class="btn btn-amber btn-sm" type="button">Approve (Negotiation)</button>
          <button id="btn-resolve-won" class="btn btn-emerald btn-sm" type="button">Verify Payment &amp; Mark Won</button>
          <button id="btn-resolve-lost" class="btn btn-rose btn-sm" type="button">Mark Lost</button>
        </div>
      </div>
    `
    : (detail.stage !== "WON" && detail.stage !== "LOST")
    ? `
      <div class="sub-card" style="margin-top:10px;">
        <div style="font-size:11.5px;font-weight:700;color:var(--subtle);text-transform:uppercase;margin-bottom:6px;">Owner Stage Controls</div>
        <input id="resolve-note-input" type="text" value="" placeholder="Enter stage update note (optional)..." />
        ${paymentGateHtml}
        <div class="escalation-actions">
          <button id="btn-resolve-won" class="btn btn-emerald btn-sm" type="button">Verify Payment &amp; Mark Won</button>
          <button id="btn-resolve-lost" class="btn btn-rose btn-sm" type="button">Mark Lost</button>
        </div>
      </div>
    `
    : "";

  const quotesHtml = (detail.quotations || []).length
    ? detail.quotations
        .map((q) => {
          const itemMeta = Array.isArray(q.items) && q.items.length ? q.items[0] : {};
          const stockLine =
            itemMeta.in_stock === false
              ? `<div class="muted" style="color:var(--amber);">Partial stock: ${itemMeta.available_stock ?? 0} in stock, ${itemMeta.backorder_qty ?? 0} backorder (Dispatch: ${itemMeta.estimated_dispatch_days ?? 7}d)</div>`
              : itemMeta.in_stock === true
              ? `<div class="muted">In stock • Est. dispatch: ${itemMeta.estimated_dispatch_days ?? 2}d</div>`
              : "";
          const quoteBadgeClass =
            q.status === "PENDING_APPROVAL"
              ? "badge-rose"
              : ["SUPERSEDED", "REJECTED", "EXPIRED", "CANCELLED"].includes(q.status)
              ? "badge-neutral"
              : "badge-emerald";
          return `
          <div class="sub-card tabular">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
              <strong>${escapeHtml(q.quote_id)}</strong>
              <span class="badge ${quoteBadgeClass}">${escapeHtml(q.status)}</span>
            </div>
            <div class="muted">Subtotal: ${formatInr(q.subtotal_inr)} • Discount: ${q.discount_pct}% • 18% GST: ${formatInr(q.gst_inr)}</div>
            ${stockLine}
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-top:4px;">
              <strong>Grand Total: ${formatInr(q.total_inr)}</strong>
              <button class="btn btn-outline btn-sm" data-pdf-quote="${escapeHtml(q.quote_id)}" type="button">Download GST PDF</button>
            </div>
          </div>`;
        })
        .join("")
    : `<div class="muted">No quotations generated.</div>`;

  const apptsHtml = (detail.appointments || []).length
    ? detail.appointments
        .map(
          (a) => `
          <div class="sub-card">
            <strong>${escapeHtml(a.appointment_id)}</strong> • ${escapeHtml(a.slot)}
            <div class="muted">${escapeHtml(a.purpose)} (${escapeHtml(a.status)})</div>
          </div>`
        )
        .join("")
    : `<div class="muted">No appointments booked.</div>`;

  const msgsHtml = (detail.messages || []).length
    ? detail.messages
        .map((m) => {
          const role = m.role || "user";
          const isOwnerNotify = m.author === "owner_resolution";
          const cls =
            role === "assistant"
              ? `chat-assistant${isOwnerNotify ? " chat-owner-msg" : ""}`
              : role === "system"
              ? "chat-system"
              : "chat-user";
          const roleLabel = isOwnerNotify
            ? "Owner Update"
            : role === "assistant"
            ? "OpsPilot"
            : role === "system"
            ? "Audit Log"
            : "Customer";
          return `
            <div class="chat-bubble ${cls}">
              <div class="chat-meta">
                <span>${escapeHtml(roleLabel)}</span>
                ${m.timestamp ? `<span>${escapeHtml(formatTime(m.timestamp))}</span>` : ""}
              </div>
              <div>${escapeHtml(m.text)}</div>
            </div>`;
        })
        .join("")
    : `<div class="muted">No messages yet.</div>`;

  const traceHtml = (detail.trace || []).length
    ? detail.trace
        .map(
          (t) => `
          <div class="trace-row">
            <span><strong>${escapeHtml(t.node)}</strong> <span class="muted">(${escapeHtml(t.status)})</span></span>
            <span class="tabular muted">${t.duration_ms ?? 0} ms</span>
          </div>`
        )
        .join("")
    : `<div class="muted">No execution trace.</div>`;

  contentEl.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;">
      <div>
        <h3 style="margin:0;font-size:16px;">${escapeHtml(c.name || "Unknown Lead")}</h3>
        <div class="muted tabular">${escapeHtml(detail.phone)} ${c.city ? `• ${escapeHtml(c.city)}` : ""} ${c.business ? `• ${escapeHtml(c.business)}` : ""}</div>
      </div>
      <span class="badge ${stageBadgeClass(detail.stage)}">${escapeHtml(detail.stage)}</span>
    </div>

    <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:8px;">
      <span class="badge badge-indigo">Lead Score: ${c.lead_score}/100</span>
      <span class="badge badge-neutral">Priority: ${escapeHtml(c.priority)}</span>
      <span class="badge badge-neutral">Lang: ${escapeHtml((detail.language || "en").toUpperCase())}</span>
      ${c.budget_inr ? `<span class="badge badge-emerald tabular">Budget: ${formatInr(c.budget_inr)}</span>` : ""}
      ${c.custom_fields?.payment_verified ? `<span class="badge badge-emerald">Payment Verified${c.custom_fields?.payment_reference ? ` • ${escapeHtml(c.custom_fields.payment_reference)}` : ""}</span>` : ""}
    </div>
    <div class="score-bar-track"><div class="score-bar-fill" style="width:${Math.min(100, Math.max(0, c.lead_score || 0))}%"></div></div>
    ${tagsHtml ? `<div class="tag-row">${tagsHtml}</div>` : ""}

    ${escalationBanner}

    ${
      pendingCount > 0
        ? `<div style="margin-top:10px;"><button id="btn-inspector-ff" class="btn btn-primary btn-sm" type="button">Fast-Forward Next Follow-up (${pendingCount} pending)</button></div>`
        : ""
    }

    <div class="inspector-section">
      <h4>Owner Brief &amp; AI Summary</h4>
      <div class="sub-card">
        <div><strong>Intent:</strong> ${escapeHtml(summary.intent || "--")} • <strong>Sentiment:</strong> ${escapeHtml(summary.sentiment || "--")}</div>
        <div><strong>Next Best Action:</strong> ${escapeHtml(summary.next_best_action || "--")}</div>
        <div class="muted" style="margin-top:4px;">${escapeHtml(summary.owner_brief || "Summary unavailable.")}</div>
      </div>
    </div>

    <div class="inspector-section">
      <h4>Quotations &amp; Appointments</h4>
      ${quotesHtml}
      ${apptsHtml}
    </div>

    <div class="inspector-section">
      <h4>Conversation Transcript</h4>
      <div class="chat-list">${msgsHtml}</div>
    </div>

    <div class="inspector-section">
      <h4>LangGraph Execution Trace</h4>
      ${traceHtml}
    </div>
  `;

  document.getElementById("btn-resolve-counter")?.addEventListener("click", () =>
    resolveLeadEscalation(detail.phone, "NEGOTIATION", { counterOffer: true })
  );
  document.getElementById("btn-resolve-neg")?.addEventListener("click", () =>
    resolveLeadEscalation(detail.phone, "NEGOTIATION")
  );
  document.getElementById("btn-resolve-won")?.addEventListener("click", () =>
    resolveLeadEscalation(detail.phone, "WON")
  );
  document.getElementById("btn-resolve-lost")?.addEventListener("click", () =>
    resolveLeadEscalation(detail.phone, "LOST")
  );
  contentEl.querySelectorAll("[data-pdf-quote]").forEach((btn) => {
    btn.addEventListener("click", () => downloadQuotationPdf(btn.dataset.pdfQuote));
  });
  document.getElementById("btn-inspector-ff")?.addEventListener("click", () =>
    runFastForward(detail.phone)
  );
}

async function downloadQuotationPdf(quoteId) {
  if (!quoteId) return;
  try {
    const headers = new Headers();
    const key = getApiKey();
    if (key) {
      headers.set("X-OpsPilot-Key", key);
    }
    const resp = await fetch(`/api/v1/quotations/${encodeURIComponent(quoteId)}/pdf`, {
      headers,
    });
    if (resp.status === 401) {
      openApiKeyModal();
      throw new Error("API key required or invalid (HTTP 401)");
    }
    if (!resp.ok) {
      throw new Error(`Failed to download PDF (${resp.status})`);
    }
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    window.open(url, "_blank", "noopener");
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function renderMermaidDiagram() {
  if (!state.mermaidText) {
    try {
      const res = await apiFetch("/api/v1/graph/mermaid");
      state.mermaidText = res.mermaid;
    } catch (err) {
      document.getElementById("mermaid-fallback").textContent = `Unable to load graph: ${err.message}`;
      return;
    }
  }

  const container = document.getElementById("mermaid-container");
  const mermaid = window.__opspilotMermaid;
  if (mermaid && typeof mermaid.render === "function") {
    try {
      const { svg } = await mermaid.render("opspilot-mermaid-svg", state.mermaidText);
      container.innerHTML = svg;
      return;
    } catch {
      // Fall back to preformatted mermaid text below
    }
  }
  container.innerHTML = `<pre id="mermaid-fallback" class="code-block">${escapeHtml(state.mermaidText)}</pre>`;
}

window.__renderMermaidIfReady = () => {
  if (state.mermaidText) {
    renderMermaidDiagram();
  }
};

async function selectLead(phone) {
  if (!phone) return;
  state.selectedPhone = phone;
  if (state.overview) {
    renderPipeline(state.overview);
  }
  try {
    const detail = await apiFetch(`/api/v1/conversations/${encodeURIComponent(phone)}`);
    state.selectedDetail = detail;
    renderInspector(detail);
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function refreshDashboard(preferredPhone = null) {
  try {
    const overview = await apiFetch("/api/v1/dashboard/overview");
    state.overview = overview;
    renderHeaderAndKpis(overview);
    renderPipeline(overview);
    renderFollowups(overview);
    renderActivityAndOutbox(overview);

    const targetPhone =
      preferredPhone ||
      (overview.leads.some((l) => l.phone === state.selectedPhone) ? state.selectedPhone : null) ||
      (overview.leads[0]?.phone ?? null);

    if (targetPhone) {
      await selectLead(targetPhone);
    } else {
      state.selectedPhone = null;
      state.selectedDetail = null;
      renderInspector(null);
    }
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function runFastForward(phone) {
  try {
    const res = await apiFetch(`/api/v1/demo/fast-forward/${encodeURIComponent(phone)}?steps=1`, {
      method: "POST",
    });
    if (res.count === 0) {
      showToast("No pending follow-ups left for this lead.", "ok");
    } else {
      const step = res.executed[0];
      showToast(`Executed Step ${step.step_number} (${step.channel}) -> ${step.status}`, "ok");
    }
    await refreshDashboard(res.phone || phone);
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function triggerVoiceOutcome(phone, outcome) {
  try {
    const res = await apiFetch("/api/v1/webhooks/kipps/voice-outcome", {
      method: "POST",
      body: JSON.stringify({
        phone,
        outcome,
        transcript:
          outcome === "success"
            ? "Customer re-engaged on voice call and requested revised delivery timeline."
            : "Customer did not answer automated voice fallback.",
      }),
    });
    showToast(`Voice outcome '${outcome}' processed -> stage ${res.stage}`, "ok");
    await refreshDashboard(res.phone || phone);
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function resolveLeadEscalation(phone, nextStage, options = {}) {
  if (state.resolvingEscalation) return;
  const noteInput = document.getElementById("resolve-note-input");
  const defaultNote = options.counterOffer
    ? "Counter-offer by owner"
    : nextStage === "LOST"
    ? "Closed by owner"
    : nextStage === "WON"
    ? "Payment verified by owner"
    : "Approved by owner";
  const note = (noteInput?.value || "").trim() || defaultNote;
  const verifyCheckbox = document.getElementById("verify-payment-checkbox");
  const paymentRefInput = document.getElementById("payment-ref-input");
  const paymentRef = (paymentRefInput?.value || "").trim() || null;

  const bodyPayload = {
    resolution_note: note,
    next_stage: nextStage,
    target_stage: nextStage,
  };
  if (options.counterOffer) {
    const counterInput = document.getElementById("counter-discount-input");
    const rawPct = (counterInput?.value || "").trim();
    const pct = Number(rawPct);
    if (rawPct === "" || Number.isNaN(pct) || pct < 0 || pct > 50) {
      showToast("Enter a valid Counter % between 0 and 50.", "error");
      counterInput?.focus();
      return;
    }
    bodyPayload.counter_discount_pct = pct;
    bodyPayload.target_stage = "NEGOTIATION";
  } else if (nextStage === "WON") {
    if (!verifyCheckbox?.checked) {
      showToast("Confirm 'Payment received & verified' before marking lead WON.", "error");
      verifyCheckbox?.focus();
      return;
    }
    bodyPayload.payment_verified = true;
    bodyPayload.payment_reference = paymentRef;
  }

  const actionButtons = [
    document.getElementById("btn-resolve-counter"),
    document.getElementById("btn-resolve-neg"),
    document.getElementById("btn-resolve-won"),
    document.getElementById("btn-resolve-lost"),
  ].filter(Boolean);
  state.resolvingEscalation = true;
  actionButtons.forEach((btn) => {
    btn.disabled = true;
  });

  try {
    const res = await apiFetch(`/api/v1/conversations/${encodeURIComponent(phone)}/resolve`, {
      method: "POST",
      body: JSON.stringify(bodyPayload),
    });
    if (res.duplicate_ignored) {
      showToast(`Already resolved -> ${res.stage}`, "ok");
    } else if (options.counterOffer) {
      showToast(`Counter-offer (${bodyPayload.counter_discount_pct}%) sent -> ${res.stage}`, "ok");
    } else if (nextStage === "WON") {
      showToast(`Payment verified & lead marked WON${paymentRef ? ` (${paymentRef})` : ""}.`, "ok");
    } else {
      showToast(`Escalation resolved -> ${res.stage}`, "ok");
    }
    await refreshDashboard(res.phone || phone);
  } catch (err) {
    showToast(err.message, "error");
    actionButtons.forEach((btn) => {
      if (document.body.contains(btn)) btn.disabled = false;
    });
  } finally {
    state.resolvingEscalation = false;
  }
}

function switchTab(tabName) {
  state.activeTab = tabName;
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === tabName);
  });
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    panel.classList.toggle("active", panel.id === `tab-${tabName}`);
  });
  if (tabName === "workflow") {
    renderMermaidDiagram();
  }
}

function wireEvents() {
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  const handleSeed = async () => {
    try {
      const seedRes = await apiFetch("/api/v1/demo/seed", { method: "POST" });
      showToast("Seeded 4 realistic customer journeys (0 Kipps live credits used).", "ok");
      const firstLead =
        seedRes.overview?.leads?.find((l) => l.phone === "+919820112233") ||
        seedRes.overview?.leads?.[0];
      await refreshDashboard(firstLead?.phone || null);
    } catch (err) {
      showToast(err.message, "error");
    }
  };

  document.getElementById("btn-sync-catalog")?.addEventListener("click", async () => {
    const btn = document.getElementById("btn-sync-catalog");
    if (btn) btn.disabled = true;
    try {
      const res = await apiFetch("/api/v1/catalog/sync", { method: "POST" });
      if (res.last_error) {
        showToast(
          `Catalogue sync warning (${res.source}, ${res.sku_count} SKUs): ${res.last_error}`,
          "error"
        );
      } else {
        showToast(
          `Catalogue synced from ${res.source === "google_sheet" ? "Google Sheet" : "Local JSON"} (${res.sku_count} SKUs).`,
          "ok"
        );
      }
      await refreshDashboard();
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  document.getElementById("btn-seed").addEventListener("click", handleSeed);
  document.getElementById("btn-empty-seed").addEventListener("click", handleSeed);
  document.getElementById("btn-empty-sim").addEventListener("click", () => switchTab("simulator"));

  document.getElementById("btn-reset").addEventListener("click", async () => {
    try {
      await apiFetch("/api/v1/demo/reset", { method: "POST" });
      state.selectedPhone = null;
      showToast("Demo data cleared (Kipps credit audit log preserved).", "ok");
      await refreshDashboard();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  document.getElementById("btn-refresh").addEventListener("click", () => refreshDashboard());
  document.getElementById("btn-sync-delivery-status")?.addEventListener("click", async () => {
    const btn = document.getElementById("btn-sync-delivery-status");
    if (btn) btn.disabled = true;
    try {
      const res = await apiFetch("/api/v1/followups/sync-delivery-status", { method: "POST" });
      if (Array.isArray(res.errors) && res.errors.length > 0 && res.processed === 0) {
        showToast(
          `Delivery status sync failed (${res.errors.length} error(s)): ${res.errors[0].error}`,
          "error"
        );
      } else {
        const highlights = [];
        if (res.read_events) highlights.push(`${res.read_events} READ`);
        if (res.replied_events) highlights.push(`${res.replied_events} REPLIED`);
        if (res.failed_events) highlights.push(`${res.failed_events} FAILED`);
        const suffix = highlights.length ? ` (${highlights.join(", ")})` : "";
        showToast(`Synced ${res.processed ?? 0} delivery events${suffix}.`, "ok");
      }
      await refreshDashboard();
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  });

  document.getElementById("btn-run-due").addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/v1/followups/run-due", { method: "POST" });
      showToast(`Executed ${res.count} due follow-up job(s).`, "ok");
      await refreshDashboard();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // Simulator presets
  document.querySelectorAll("#sim-presets .preset-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      const preset = SIM_PRESETS[btn.dataset.preset];
      if (!preset) return;
      document.getElementById("sim-phone").value = preset.phone;
      document.getElementById("sim-name").value = preset.name;
      document.getElementById("sim-text").value = preset.text;
    });
  });

  // Simulator submit
  document.getElementById("sim-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const phone = document.getElementById("sim-phone").value.trim();
    const senderName = document.getElementById("sim-name").value.trim();
    const text = document.getElementById("sim-text").value.trim();
    const resultEl = document.getElementById("sim-result");

    try {
      const res = await apiFetch("/api/v1/ops/process", {
        method: "POST",
        body: JSON.stringify({
          phone,
          sender_name: senderName || null,
          text,
          channel: "whatsapp",
        }),
      });
      const tags = (res.kipps_agent_directives?.tags_to_apply || [])
        .map((t) => `<span class="tag-chip">${escapeHtml(t)}</span>`)
        .join("");

      resultEl.classList.remove("hidden");
      resultEl.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px;">
          <strong>Grounded Reply (${escapeHtml((res.language || "en").toUpperCase())})</strong>
          <span class="badge ${res.escalated ? "badge-rose" : "badge-emerald"}">${res.escalated ? "ESCALATED TO HUMAN" : "AI RESOLVED"}</span>
        </div>
        <div style="background:#fff;padding:10px;border-radius:6px;border:1px solid var(--border);margin-bottom:8px;">${escapeHtml(res.reply_text)}</div>
        <div class="tag-row" style="margin-bottom:8px;">${tags}</div>
        <details>
          <summary class="muted" style="cursor:pointer;">Kipps Agent Directives</summary>
          <pre class="code-block" style="margin-top:6px;">${escapeHtml(JSON.stringify(res.kipps_agent_directives, null, 2))}</pre>
        </details>
      `;
      showToast("Simulated WhatsApp turn completed.", "ok");
      await refreshDashboard(res.contact?.phone || phone);
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // API Key modal
  document.getElementById("btn-api-key").addEventListener("click", openApiKeyModal);
  document.getElementById("btn-api-key-cancel").addEventListener("click", closeApiKeyModal);
  document.getElementById("btn-api-key-clear").addEventListener("click", () => {
    sessionStorage.removeItem(API_KEY_STORAGE);
    document.getElementById("api-key-input").value = "";
    closeApiKeyModal();
    refreshDashboard();
  });
  document.getElementById("api-key-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const val = document.getElementById("api-key-input").value.trim();
    if (val) {
      sessionStorage.setItem(API_KEY_STORAGE, val);
    } else {
      sessionStorage.removeItem(API_KEY_STORAGE);
    }
    closeApiKeyModal();
    await refreshDashboard();
  });
}

document.addEventListener("DOMContentLoaded", () => {
  switchTab("pipeline");
  wireEvents();
  refreshDashboard();
});
