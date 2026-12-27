"use strict";
const $ = (s, r = document) => r.querySelector(s);
const h = (tag, attrs = {}, ...kids) => {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === "class") el.className = v; else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  return el;   // text is always inserted as text nodes: OCR output is untrusted and never parsed as HTML
};
const inr = n => n == null ? "-" : "₹" + Number(n).toLocaleString("en-IN", { maximumFractionDigits: 2 });
const officer = () => localStorage.getItem("officer") || "Pilot officer 1";
const OTHER = "Another name…";
function officerList() {   // the five pilot officers, plus a name typed earlier
  const names = [1, 2, 3, 4, 5].map(n => "Pilot officer " + n); if (!names.includes(officer())) names.push(officer());
  $("#officer").replaceChildren(...[...names, OTHER].map(n => h("option", { value: n }, n))); $("#officer").value = officer();
}
officerList();
$("#officer").addEventListener("change", e => {
  const name = e.target.value === OTHER ? (prompt("Your name, as it should appear in the audit trail") || "").trim() : e.target.value;
  if (name.length >= 2) localStorage.setItem("officer", name);
  officerList();
});
async function api(path, opts = {}) {
  if (opts.method) seen.clear();   // something is being changed: what was remembered may no longer hold
  const r = await fetch(path, { ...opts, headers: { "X-Officer": officer(), ...(opts.body && !(opts.body instanceof FormData) ? { "content-type": "application/json" } : {}), ...(opts.headers || {}) } });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.detail || j.error || r.statusText);
  return j;
}
// Screens draw at once from the last answer seen (v.peek), then again from the server's reply.
const seen = new Map();
async function load(v, path) {
  if (v.peek) { if (!seen.has(path)) throw new Error("not seen yet"); return seen.get(path); }
  const j = await api(path); seen.delete(path); seen.set(path, j);
  if (seen.size > 60) seen.delete(seen.keys().next().value);
  return j;
}
async function fromMemory(v, draw) { v.peek = true; try { await draw(v); } catch (e) { /* first visit: "Loading…" stays */ } v.peek = false; }
const ahead = path => { if (!seen.has(path)) load({}, path).catch(() => {}); };
const claimPath = id => "/api/claims/" + encodeURIComponent(id) + "?wait=false";
const badge = (v, label) => v ? h("span", { class: "badge b-" + v }, label || v.replace("_", " ")) : h("span", { class: "muted" }, "-");
// Hosts without a background worker (Vercel) run waiting claims inside this request; elsewhere it returns at once.
let working = false;
function runWaiting() {
  if (working) return;
  working = true;
  fetch("/api/work", { method: "POST" }).catch(() => {}).finally(() => { working = false; });
}
const unfinished = r => r.status === "queued" || r.status === "processing";
let timer = null, tab = "tower", openId = null;
document.querySelectorAll("nav button").forEach(b => b.onclick = () => { tab = b.dataset.tab; openId = null; render(); });
function setNav() { document.querySelectorAll("nav button").forEach(b => b.classList.toggle("on", b.dataset.tab === tab && !openId)); }
// Draw now, then again `ms` after each reply has arrived, for as long as this view is still on screen.
async function keepFresh(v, draw, ms) {
  await draw(v);
  if (v.isConnected) timer = setTimeout(() => keepFresh(v, x => draw(x).catch(() => {}), ms), ms);
}
async function show(v, draw, ms) { await fromMemory(v, draw); await (ms ? keepFresh(v, draw, ms) : draw(v)); }
async function render() {
  clearTimeout(timer); setNav();
  // Every render gets its own element: a slow reply for a tab the user has left draws into a detached one and is never seen.
  const v = h("div", {}, h("p", { class: "hint" }, "Loading…")); $("#view").replaceChildren(v);
  try {
    if (openId) return await claimView(v, openId);
    if (tab === "tower") return await show(v, towerView, 3000);
    if (tab === "metrics") return await show(v, metricsView);
    if (tab === "analytics") return await show(v, analyticsView, 5000);
    if (tab === "rollout") return await show(v, rolloutView);
    if (tab === "support") return await show(v, supportView);
    if (tab === "evals") return await show(v, evalsView);
    await show(v, queueView, 3000);
  } catch (e) { v.replaceChildren(h("p", { class: "flag" }, e.message)); }
}
let qView = "all", qOffset = 0, qFind = "", qTimer = null, hoverTimer = null;
const findBox = h("input", { type: "search", placeholder: "Claim, patient or policy", "aria-label": "Search claims", style: "width:210px", oninput: () => { clearTimeout(qTimer); qTimer = setTimeout(() => { qFind = findBox.value.trim(); qOffset = 0; render(); }, 350); } });
const QUEUES = [
  ["work", "All open", "Everything not decided yet: in progress first, then by lane priority and age."],
  ["attention", "Needs attention", "Failed, flagged, missing a fact, or a rejection to confirm: a person must check these before anything is paid."],
  ["processing", "Processing", "Waiting to be read or being read now."],
  ["ready", "Ready to decide", "Calculated with no open question: approve or override."],
  ["decided", "Decided", "Decided, latest first: clean approvals and rejections by the officer agent, the rest by a person."],
  ["all", "All", "Every claim, newest first."]];
const QPAGE = 50;
async function queueView(v) {
  const { counts, rows, total, review_due } = await load(v, `/api/queue?view=${qView}&limit=${QPAGE}&offset=${qOffset}&q=${encodeURIComponent(qFind)}`);
  if ((counts.processing || review_due) && !v.peek) runWaiting();
  const t = h("table", {}, h("thead", {}, h("tr", {}, ...["Claim", "Patient", "Lane", "Decision", "Payable", "Billed", "Signals", "Status", "Machine time"].map((x, i) => h("th", { class: i === 4 || i === 5 ? "num" : "" }, x)))),
    h("tbody", {}, rows.map(r => h("tr", { class: "click", onmouseenter: () => { clearTimeout(hoverTimer); hoverTimer = setTimeout(() => ahead(claimPath(r.claim_id)), 120); }, onmouseleave: () => clearTimeout(hoverTimer), onclick: () => { openId = r.claim_id; render(); } },
      h("td", {}, r.claim_id, r.legal_hold ? h("span", { class: "chip", title: "legal hold" }, "hold") : "", r.care === "daycare" ? h("span", { class: "chip", title: "claim type" }, "day care") : ""), h("td", {}, r.patient || "-"), h("td", {}, badge(r.lane)),
      h("td", {}, r.final_decision ? h("span", {}, decisionTag(r.final_decision), " ", h("span", { class: "muted" }, "by " + r.officer))
        : r.status === "ready" ? h("span", { title: "Recommended by the copilot; an officer decides" }, decisionTag(r.decision)) : h("span", { class: "muted" }, "-")),
      h("td", { class: "num" }, inr(r.final_payable ?? r.payable)), h("td", { class: "num" }, inr(r.billed)),
      h("td", {}, (r.flags || []).map(f => h("span", { class: "flag" }, f))),
      h("td", {}, r.status === "ready" ? (r.push_state ? "core: " + r.push_state : "ready") : r.status === "failed" ? h("span", { class: "flag", title: r.error }, "failed") : h("span", {}, r.step || r.status, " ", r.progress && r.progress.total ? h("div", { class: "prog" }, h("i", { style: `width:${100 * r.progress.done / r.progress.total}%` })) : "")),
      h("td", { class: "num" }, r.processing_s != null ? r.processing_s + " s" : "-")))));
  const seg = ([name, label, about]) => h("button", { class: "seg" + (qView === name ? " primary" : "") + (name === "attention" && counts.attention ? " warn" : ""), title: about, "aria-pressed": String(qView === name), onclick: () => { qView = name; qOffset = 0; render(); } }, label, h("span", { class: "cnt" }, counts[name].toLocaleString("en-IN")));
  const typing = document.activeElement === findBox;
  const from = total ? qOffset + 1 : 0, to = qOffset + rows.length;
  v.replaceChildren(h("div", { class: "row", style: "margin-bottom:8px" }, QUEUES.map(seg), h("span", { class: "spacer" }), findBox,
      h("span", { class: "hint" }, `${from}-${to} of ${total.toLocaleString("en-IN")}`),
      h("button", { disabled: qOffset === 0, onclick: () => { qOffset = Math.max(0, qOffset - QPAGE); render(); } }, "‹ Prev"),
      h("button", { disabled: to >= total, onclick: () => { qOffset += QPAGE; render(); } }, "Next ›")),
    h("p", { class: "hint" }, QUEUES.find(q => q[0] === qView)[2]), rows.length ? t : h("p", { class: "card muted" }, qFind ? `No claim here matches "${qFind}".` : "No claims here right now."));
  if (typing) findBox.focus();
}
// Tickets claimants raise in their chatbot. The answer typed here is what the claimant reads next time they check the claim.
function ticketCount(n) { document.querySelector('nav [data-tab="support"]').textContent = n ? `Support (${n})` : "Support"; }
async function supportView(v) {
  const { open, rows } = await load(v, "/api/tickets"); ticketCount(open);
  const when = t => new Date(t * 1000).toLocaleString();
  const card = t => {
    const box = h("textarea", { rows: 2, maxlength: 1000, placeholder: "Answer to the claimant (10 characters or more)", "aria-label": "Answer to " + t.ticket_id, style: "width:100%;box-sizing:border-box;margin:8px 0" }), msg = h("span", { style: "color:var(--bad)" });
    const send = async () => { msg.textContent = ""; try { await api(`/api/tickets/${encodeURIComponent(t.ticket_id)}/close`, { method: "POST", body: JSON.stringify({ answer: box.value.trim() }) }); render(); } catch (e) { msg.textContent = box.value.trim().length < 10 ? "Write an answer of at least 10 characters." : e.message; } };
    return h("div", { class: "card", style: "margin-bottom:10px" },
      h("div", { class: "row" }, h("b", {}, t.ticket_id), h("a", { class: "lnk", onclick: () => { openId = t.claim_id; render(); } }, t.claim_id), h("span", { class: "muted" }, [t.patient, t.policy_number].filter(Boolean).join(" · ")),
        h("span", { class: "spacer" }), h("span", { class: "hint" }, t.status === "open" ? "raised " + when(t.created) : `answered by ${t.closed_by}, ${when(t.closed_at)}`)),
      h("p", { style: "white-space:pre-wrap;margin:8px 0" }, h("span", { class: "muted" }, "Expects: "), t.expectation),
      t.status === "open" ? h("div", {}, box, h("div", { class: "row" }, h("button", { class: "primary", onclick: send }, "Send answer and close"), msg)) : h("p", { class: "muted" }, "Answer: " + t.answer));
  };
  const part = (title, list, none) => h("div", {}, h("h3", {}, title), list.length ? list.map(card) : h("p", { class: "card muted" }, none));
  v.replaceChildren(h("p", { class: "hint" }, "Requests raised in the claimant chatbot. Claimants see only the status of a claim there; anything more is answered here by a person."),
    part(`Open (${open})`, rows.filter(t => t.status === "open"), "No open tickets."), part("Answered", rows.filter(t => t.status !== "open"), "None yet."));
}
api("/api/tickets?limit=1").then(r => ticketCount(r.open)).catch(() => {});
async function metricsView(v) {
  const [m, a] = await Promise.all([load(v, "/api/metrics"), load(v, "/api/audit/verify")]);
  const card = (t, big, sub) => h("div", { class: "card" }, h("h3", {}, t), h("div", { class: "big" }, big), h("div", { class: "hint" }, sub));
  v.replaceChildren(h("div", { class: "metric" },
    card("Machine turnaround (median)", m.machine_turnaround_s.p50 != null ? m.machine_turnaround_s.p50 + " s" : "-", "p95 " + (m.machine_turnaround_s.p95 ?? "-") + " s · baseline today is " + m.baseline_turnaround_days + " days"),
    card("Officer time to decision (median)", m.officer_decision_s.p50 != null ? m.officer_decision_s.p50 + " s" : "-", `${m.officer_decided} decided by a person · ${m.auto_decided} automatically`),
    card("Override rate", m.override_rate != null ? (m.override_rate * 100).toFixed(0) + "%" : "-", m.overrides + " overrides, of the claims a person decided"),
    card("Queue depth", m.queue_depth, m.claims + " claims in total"),
    card("Audit trail", a.intact ? "intact" : "BROKEN at #" + a.first_broken_seq, "hash-chained: editing any past event breaks every later hash")),
    h("div", { class: "card" }, h("h3", {}, "Lanes and recommendations"), h("div", {}, Object.entries(m.by_lane).map(([k, n]) => h("span", { style: "margin-right:14px" }, badge(k), " " + n))), h("div", { style: "margin-top:8px" }, Object.entries(m.by_decision).map(([k, n]) => h("span", { style: "margin-right:14px" }, badge(k), " " + n)))));
}
// ---- tiny dependency-free SVG charts (text is set via textContent: nothing from a claim is parsed as markup)
const NS = "http://www.w3.org/2000/svg";
const svg = (tag, attrs = {}, text) => { const e = document.createElementNS(NS, tag); for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v); if (text != null) e.textContent = text; return e; };
const PALETTE = { approve: "#2a9d5c", partial: "#3b7cff", reject: "#d64545", query: "#e0912b", fast_track: "#2a9d5c", standard: "#3b7cff", reject_review: "#d64545", investigate: "#e0912b" };
function barChart(data, { color = "#3b7cff", fmt = x => x, height = 22 } = {}) {   // horizontal bars: [{label, value, color?}]
  const w = 420, lab = 130, max = Math.max(1, ...data.map(d => d.value));
  const s = svg("svg", { viewBox: `0 0 ${w} ${data.length * height + 4}`, width: "100%", role: "img" });
  data.forEach((d, i) => {
    const y = i * height + 2, bw = Math.max(1, (w - lab - 70) * d.value / max);
    s.append(svg("text", { x: 0, y: y + 14, fill: "currentColor", "font-size": 12 }, String(d.label).replace(/_/g, " ")),
      svg("rect", { x: lab, y: y + 2, width: bw, height: height - 7, rx: 3, fill: d.color || PALETTE[d.label] || color }),
      svg("text", { x: lab + bw + 6, y: y + 14, fill: "currentColor", "font-size": 12 }, fmt(d.value)));
  });
  return s;
}
function colChart(data, { color = "#3b7cff" } = {}) {                            // vertical bars: [{label, n}]
  const w = 420, h = 130, max = Math.max(1, ...data.map(d => d.n)), bw = w / data.length;
  const s = svg("svg", { viewBox: `0 0 ${w} ${h + 22}`, width: "100%", role: "img" });
  data.forEach((d, i) => { const bh = (h - 18) * d.n / max;
    s.append(svg("rect", { x: i * bw + 6, y: h - bh, width: bw - 12, height: bh, rx: 3, fill: color }),
      svg("text", { x: i * bw + bw / 2, y: h - bh - 4, "text-anchor": "middle", fill: "currentColor", "font-size": 11 }, String(d.n)),
      svg("text", { x: i * bw + bw / 2, y: h + 14, "text-anchor": "middle", fill: "currentColor", "font-size": 11 }, d.label)); });
  return s;
}
const pct = x => x == null ? "-" : (x * 100).toFixed(x === 1 ? 0 : 1) + "%";
const tile = (t, big, sub) => h("div", { class: "card" }, h("h3", {}, t), h("div", { class: "big" }, big), h("div", { class: "hint" }, sub || ""));
const entries = o => Object.entries(o || {}).map(([label, value]) => ({ label: String(label), value })).sort((a, b) => b.value - a.value);
async function analyticsView(v) {
  const a = await load(v, "/api/analytics");
  if (!a.claims) return v.replaceChildren(h("p", { class: "muted" }, "No processed claims yet. Submit a claim to see live statistics."));
  const ms = a.step_latency_s, steps = Object.entries(ms).map(([k, o]) => ({ label: k, value: o.mean, color: "#7a8bff" }));
  v.replaceChildren(h("p", { class: "hint" }, "Live over all processed claims; refreshes every 5 s."),
    h("div", { class: "metric" }, tile("Claims processed", a.claims, "ready for officers"), tile("Billed", inr(a.billed), "across all claims"),
      tile("Payable", inr(a.payable), pct(a.payable_ratio) + " of billed"), tile("Deducted by rules", inr(a.deducted), "each rupee has a clause"),
      tile("Cost per claim", "₹" + a.cost_inr.per_claim, "compute + LLM tokens")),
    h("div", { class: "grid" },
      h("div", {}, h("div", { class: "card" }, h("h3", {}, "Recommendations"), barChart(entries(a.decisions))),
        h("div", { class: "card" }, h("h3", {}, "Lanes (where officer attention goes)"), barChart(entries(a.lanes))),
        h("div", { class: "card" }, h("h3", {}, "Fraud and quality signals"), Object.keys(a.flags).length ? barChart(entries(a.flags), { color: "#d64545" }) : h("p", { class: "muted" }, "None raised."))),
      h("div", {}, h("div", { class: "card" }, h("h3", {}, "Where the money is deducted (₹ by clause)"), a.deductions_by_clause.length ? barChart(a.deductions_by_clause.map(d => ({ label: "cl. " + d.clause, value: d.amount, color: "#8a63d2" })), { fmt: inr }) : h("p", { class: "muted" }, "No deductions.")),
        h("div", { class: "card" }, h("h3", {}, "Machine turnaround distribution"), colChart(a.time_hist)),
        h("div", { class: "card" }, h("h3", {}, "Mean seconds per step"), barChart(steps, { fmt: x => x + " s" })))));
}
// The 2027 change request, before and after, and bills whose numbers do not agree.
function yearCard(cr) {
  if (!cr) return "";
  const say = r => `${r.decision}${r.payable != null ? " " + inr(r.payable) : ""}`, old = Object.fromEntries(cr.results_before.map(r => [r.id, r]));
  const sum = (t, r) => tile(t, `${r.passed}/${r.cases}`, `amounts right ${r.amounts_right}/${r.amounts_compared} · mean error ${inr(r.mean_error_inr)}`);
  return h("div", { class: "card", id: "year-eval" }, h("h3", {}, "Change request: policy year 2027, and bills that must add up"),
    h("p", { class: "hint" }, "Made-up claims drawn as page images and read by real OCR. “Before” judges the same claims with the 2026 rules."),
    h("div", { class: "metric" }, sum("Before the change", cr.before), sum("After the change", cr.after), sum("Bills that must add up", cr.books)),
    h("table", {}, h("thead", {}, h("tr", {}, ["Case", "Claim type", "Rules", "Expected", "Before", "Now", ""].map(x => h("th", {}, x)))),
      h("tbody", {}, cr.results.map(r => h("tr", {}, h("td", {}, r.about), h("td", {}, CARE[r.got.claim_type]), h("td", {}, r.got.rules_version), h("td", {}, say(r.expected)), h("td", { class: "muted" }, old[r.id] ? say(old[r.id].got) : "-"), h("td", {}, say(r.got)), h("td", {}, r.ok ? "✓" : "✗"))))));
}
async function evalsView(v) {
  const e = await load(v, "/api/evals"), g = e.gold && e.gold.summary, st = e.stress, rj = e.reject;
  if (!g) return v.replaceChildren(h("p", { class: "muted" }, "Run python evals/run_evals.py to produce a report."));
  const pe = g.payable_abs_error_inr, ff = g.fraud_flags;
  const kinds = ["approve", "partial", "reject", "query"], total = row => Object.values(row || {}).reduce((a, b) => a + b, 0);
  const matrix = m => h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Expected ↓ / given →"), ...kinds.map(x => h("th", { class: "num" }, x)), h("th", { class: "num" }, "cases"))),
    h("tbody", {}, kinds.map(k => h("tr", {}, h("td", {}, badge(k)), ...kinds.map(x => h("td", { class: "num" }, (m[k] || {})[x] || "·")), h("td", { class: "num muted" }, total(m[k]))))));
  const rejects = rj ? h("div", { class: "card", id: "reject-eval" }, h("h3", {}, `Rejection test: ${rj.passed} of ${rj.cases} correct`),
    h("p", { class: "hint" }, "Real scanned claims with a chosen policy start date or a rewritten diagnosis. The expected answer comes from the policy wording. Cases just past a limit, and accidents, must not be rejected."),
    h("div", { class: "grid" }, h("div", {}, matrix(rj.confusion)), h("table", {}, h("thead", {}, h("tr", {}, ["Case", "Claim", "Clause", "Expected", "Given", "₹", ""].map((x, i) => h("th", { class: i === 5 ? "num" : "" }, x)))),
      h("tbody", {}, rj.results.map(r => h("tr", { title: r.reason }, h("td", {}, r.group), h("td", {}, r.claim_id), h("td", {}, r.clause || "-"), h("td", {}, badge(r.expected)), h("td", {}, badge(r.decision)), h("td", { class: "num" }, inr(r.payable)), h("td", {}, r.ok ? "✓" : h("span", { class: "flag" }, "miss")))))))) : "";
  const claims = e.gold.claims.filter(c => "ok" in c);
  const table = h("table", {}, h("thead", {}, h("tr", {}, ["Claim", "Gold", "Got", "Gold ₹", "Got ₹", "Error", ""].map((x, i) => h("th", { class: i > 2 && i < 6 ? "num" : "" }, x)))),
    h("tbody", {}, claims.map(c => h("tr", {}, h("td", {}, c.claim_id), h("td", {}, badge(c.gold_decision)), h("td", {}, badge(c.decision)), h("td", { class: "num" }, inr(c.gold_payable)), h("td", { class: "num" }, inr(c.payable)), h("td", { class: "num" }, inr(c.payable_error)), h("td", {}, c.ok ? "✓" : h("span", { class: "flag" }, "miss"))))));
  v.replaceChildren(h("p", { class: "hint" }, "Results of a saved test run on labelled claims, not of the claims on this site."), h("p", { class: "hint" }, `Reproduce: python evals/run_evals.py --pack <pack> · rules ${g.rules_version} · ${g.cache}`),
    h("div", { class: "metric" }, tile("Gold claims fully correct", g.fully_correct, "decision, payable, 5 fields, flags"), tile("Decision accuracy", pct(g.decision_accuracy), "exact match"),
      tile("Field F1", g.field_f1_micro, Object.entries(g.field_accuracy).map(([k, x]) => k.replace(/_/g, " ") + " " + pct(x)).join(" · ")),
      tile("Payable error", "₹" + pe.mean, `exact ${pct(pe.exact_rate)} · max ₹${pe.max}`), tile("Fraud signals", `P ${ff.precision ?? "-"} / R ${ff.recall ?? "-"}`, `tp ${ff.tp} · fp ${ff.fp} · fn ${ff.fn}`),
      tile("Cost per claim", "₹" + g.cost_inr_per_claim.mean, "max ₹" + g.cost_inr_per_claim.max)),
    st ? h("div", { class: "card" }, h("h3", {}, `Stress test: ${st.passed} of ${st.claims} fully correct`), h("p", { class: "hint" }, "Gold claims with blur, skew, JPEG damage and sensor noise, plus planted duplicates and tampered totals."),
      barChart(Object.entries(st.groups).map(([k, [p, n]]) => ({ label: k, value: p / n, color: p === n ? "#2a9d5c" : "#e0912b" })), { fmt: x => pct(x) }),
      h("table", {}, h("thead", {}, h("tr", {}, ["Signal", "Caught", "Missed", "False alarms"].map((x, i) => h("th", { class: i ? "num" : "" }, x)))), h("tbody", {}, Object.entries(st.fraudByFlag).map(([k, o]) => h("tr", {}, h("td", {}, k.replace(/_/g, " ")), h("td", { class: "num" }, o.caught), h("td", { class: "num" }, o.missed), h("td", { class: "num" }, o.falseAlarms)))))) : "",
    h("div", { class: "grid" }, h("div", { class: "card" }, h("h3", {}, "Decision confusion matrix"), matrix(g.decision_confusion), total(g.decision_confusion.reject) ? "" : h("p", { class: "hint" }, "The 20 labelled claims contain no rejection. Rejections are measured in the test below.")), h("div", { class: "card" }, h("h3", {}, "Mean seconds per step"), barChart(Object.entries(g.latency_s_per_step).map(([k, o]) => ({ label: k.replace(/_s$/, ""), value: o.mean, color: "#7a8bff" })), { fmt: x => x + " s" }))),
    yearCard(e.change_request), rejects, h("div", { class: "card" }, h("h3", {}, "Gold claims"), table));
}
// What the AI model read in the policy for this claim. It never sets an amount; a disagreement is for the officer to check.
function clauseReview(rv) {
  const why = { not_configured: "No AI model is set up, so the clauses were not reviewed.", no_policy: "The policy plan is unknown, so there were no clauses to review.", pending: "Waiting for the AI model, which has reached its limit for now. The review is finished automatically; until then a person decides.", unavailable: "The AI model did not give an answer that could be checked. The reasons above are the rules engine's own. Retry the claim to run the review again." };
  const title = h("h3", { class: "muted", style: "font-size:13px;text-transform:uppercase;margin-top:12px" }, "Clause review by the AI model");
  if (!rv || rv.status !== "done") return h("div", { id: "clause-review" }, title, h("p", {}, mark("ask", "small"), " ", rv ? why[rv.status] : "This claim was processed before clause review was added."));
  const row = c => h("details", { class: "ded" }, h("summary", {}, h("span", { class: "chip" }, "cl. " + c.clause), h("span", {}, c.why), h("span", { style: "margin-left:auto;white-space:nowrap" }, c.applies == null ? "Not enough facts" : c.applies ? "Cuts this claim" : "No effect", " ", c.agrees == null ? "" : mark(c.agrees ? "ok" : "ask", "small"))),
    h("div", { class: "body" }, c.quote ? h("q", {}, c.quote) : "No quote given."));
  return h("div", { id: "clause-review" }, title,
    rv.notes.length ? rv.notes.map(n => h("p", {}, mark("ask", "small"), " ", n)) : null, rv.clauses.map(row),
    h("p", { class: "hint" }, `${rv.model}. Quotes are checked word for word against the policy; a green tick means it agrees with the rules engine. It cannot change an amount.` + (rv.dropped ? ` ${rv.dropped} statement(s) left out because they could not be checked.` : "")));
}

// Once a claim is decided: send it to the core, or read it back from there and compare.
// Who decided before, when a decision was changed: "Pilot officer 1: partial ₹49,725 → Pilot officer 3: approve ₹62,000".
function decisionTrail(c) {
  const steps = c.audit.filter(a => ["officer.approved", "officer.overridden", "officer.auto_decided"].includes(a.action));
  return steps.length < 2 ? "" : h("div", { class: "hint" }, steps.map(a => { const f = a.detail.final || a.detail; return a.actor + ": " + f.decision + (f.payable != null ? " " + inr(f.payable) : ""); }).join(" → "));
}
function coreActions(c, id) {
  const sent = (c.outbox || []).filter(o => o.state === "confirmed").pop(), msg = h("span", { class: "hint" });
  const act = (label, path, say) => h("button", { onclick: async e => { const b = e.target; b.disabled = true; msg.className = "hint"; msg.textContent = "Asking the core…"; try { msg.textContent = say(await api(`/api/claims/${encodeURIComponent(id)}/${path}`, { method: "POST" })); } catch (x) { msg.textContent = x.message; msg.className = "flag"; } b.disabled = false; } }, label);
  return h("span", {}, sent ? h("span", { class: "pill" }, "In core · " + sent.reference) : "", " ",
    sent && sent.decision === c.final_decision && sent.amount === Math.round(c.final_payable) ? act("Check against core", "reconcile", r => r.matched ? `✓ The core has it: ${r.core.status.toLowerCase()}, ${inr(r.core.payable)}, ${r.core.reference}` : "Does not match. " + r.differences.join("; "))
      : act("Send to core", "push", r => r.state === "confirmed" ? "✓ Sent, reference " + r.reference : "Not confirmed: " + (r.error || r.state)), " ", msg);
}

const CARE = { daycare: "day care", inpatient: "inpatient" };
// Do the numbers agree with each other? Each check with its two sides; one that fails sends the claim to a person.
function booksPanel(rows, show) {
  if (!rows || !rows.length) return "";
  return h("div", { id: "books" }, h("h3", { class: "muted", style: "font-size:13px;text-transform:uppercase;margin-top:12px" }, "Do the numbers agree?"),
    h("table", {}, h("tbody", {}, rows.map(r => h("tr", r.page ? { class: "click", onclick: () => show(r.page - 1) } : {}, h("td", {}, mark(r.ok ? "ok" : "ask", "small")), h("td", {}, r.check, r.page ? h("span", { class: "muted" }, ` · p.${r.page}`) : ""),
      h("td", { class: "num" }, r.left == null ? "not read" : inr(r.left)), h("td", { class: "num" }, r.right == null ? "not read" : inr(r.right)))))));
}
// Was it a network hospital (clause 1.2)? For admissions from 2027 the co-pay depends on it; changing it calculates the claim again.
function networkPick(c, id) {
  const now = c.network == null ? "" : String(c.network), locked = c.final_decision && c.officer !== "Officer agent";
  const pick = h("select", { "aria-label": "Network hospital", disabled: !!locked, title: locked ? "An officer has already decided this claim" : "Changing it calculates the claim again" },
    [["", "network not known"], ["true", "network hospital"], ["false", "outside the network"]].map(([v, t]) => h("option", { value: v, selected: v === now, disabled: v === "" && now !== "" }, t)));
  pick.addEventListener("change", async () => { pick.disabled = true; try { await api(`/api/claims/${encodeURIComponent(id)}/network`, { method: "POST", body: JSON.stringify({ network: pick.value === "true" }) }); render(); } catch (e) { alert(e.message); pick.value = now; pick.disabled = false; } });
  return h("span", {}, " ", pick);
}

async function claimView(v, id) {
  const old = seen.get(claimPath(id));
  if (old && old.status === "ready") drawClaim(v, id, old);
  const c = await load(v, claimPath(id));
  if (unfinished(c) || ((c.result || {}).clause_review || {}).status === "pending") runWaiting();
  // Nothing new: leave the page alone, the officer may already be reading or typing in it.
  if (!old || old.status !== "ready" || JSON.stringify(old) !== JSON.stringify(c)) drawClaim(v, id, c);
}
function drawClaim(v, id, c) {
  v.replaceChildren();
  if (c.status !== "ready") {
  v.append(h("p", {}, h("button", { onclick: () => { openId = null; render(); } }, "← Queue"), "  ", id, ": ", c.status === "failed" ? h("span", {}, h("span", { class: "flag" }, "failed: " + c.error), " ", h("button", { onclick: async () => { try { await api(`/api/claims/${encodeURIComponent(id)}/retry`, { method: "POST" }); render(); } catch (e) { alert(e.message); } } }, "Retry")) : "processing (" + c.step + ")…"));
    if (c.status !== "failed" && v.isConnected) timer = setTimeout(render, 1500); return;
  }
  const res = c.result, an = c.analysis, pages = an.pages;
  let cur = 0, hl = null;
  const img = h("img", { alt: "page" }), layer = h("div"), wrap = h("div", { class: "pagewrap" }, img, layer), thumbs = h("div", { class: "thumbs" });
  const show = (i, ev) => {
    cur = i; img.src = `/api/claims/${encodeURIComponent(id)}/pages/${i}/image`; hl = ev || null; layer.replaceChildren();
    thumbs.replaceChildren(...pages.map((p, j) => h("button", { class: j === cur ? "on" : "", onclick: () => show(j) }, `p.${j + 1} ${p.doc_type}`)));
    const draw = () => { layer.replaceChildren(); if (hl && hl.page === cur) { const p = pages[cur], [x, y, w, hh] = hl.bbox; const pad = 4; layer.append(h("div", { class: "hl", style: `left:${100 * (x - pad) / p.width}%;top:${100 * (y - pad) / p.height}%;width:${100 * (w + 2 * pad) / p.width}%;height:${100 * (hh + 2 * pad) / p.height}%` })); } };
    img.onload = draw; if (img.complete) draw();
  };
  const link = ev => ev ? h("a", { onclick: () => { show(ev.page, ev); wrap.scrollIntoView({ block: "nearest" }); } }, `p.${ev.page + 1} ↗`) : h("span", { class: "muted" }, "");
  const fieldRows = [["Patient", "patient_name"], ["Admitted", "admission_date"], ["Discharged", "discharge_date"], ["Diagnosis", "diagnosis"], ["Procedure", "procedure"], ["Total billed", "total_billed"], ["Policy no.", "policy_number"]]
    .map(([label, key]) => { const f = an.fields[key] || {}; return [h("div", { class: "k" }, label), h("div", {}, f.value == null ? h("span", { class: "muted" }, "not found") : key === "total_billed" ? inr(f.value) : String(f.value), f.inferred ? h("span", { class: "hint" }, "  (inferred: " + f.inferred + ")") : ""), link(f.ev)]; }).flat();
  // several bills in one claim: each gets its own heading and subtotal, so the table can be compared with the page beside it
  const billsOf = (res.reconciliation || []).map(r => [/^Bill (\d+): lines/.exec(r.check), r.page]).filter(([m]) => m).map(([m, page]) => ({ n: m[1], page, lines: [] }));
  res.ledger.forEach(l => { const b = l.evidence && billsOf.filter(x => x.page <= l.evidence.page + 1).pop(); if (b) b.lines.push(l); });
  const sum = (ls, k) => ls.reduce((a, l) => a + l[k], 0);
  const split = billsOf.length > 1 && billsOf.flatMap(b => b.lines).length === res.ledger.length;
  const billHead = b => h("tr", { class: "click billhead", onclick: () => show(b.page - 1, b.lines[0].evidence) }, h("th", {}, `Bill ${b.n} · page ${b.page} ↗`), h("th", { class: "num" }, inr(sum(b.lines, "billed"))), h("th", { class: "num" }, inr(sum(b.lines, "payable"))), h("th", {}, "Subtotal of this bill"));
  const ledger = h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Line"), h("th", { class: "num" }, "Billed"), h("th", { class: "num" }, "Payable"), h("th", {}, "Why"))),
    h("tbody", {}, (split ? billsOf.filter(b => b.lines.length).flatMap(b => [b, ...b.lines]) : res.ledger).map(l => l.lines ? billHead(l) : h("tr", { class: "click", onclick: () => l.evidence && show(l.evidence.page, l.evidence) },
      h("td", {}, l.label, l.evidence ? " ↗" : ""), h("td", { class: "num" }, inr(l.billed)), h("td", { class: "num" }, inr(l.payable)),
      h("td", {}, l.explanation || l.reason, " ", l.clauses.map(cl => { const cite = res.citations.find(x => x.clause === cl); return h("span", { class: "chip", title: cite ? cite.text : "" }, "cl. " + cl); }))))),
    h("tfoot", {}, h("tr", {}, h("th", {}, split ? `Total of ${billsOf.length} bills` : "Total"), h("th", { class: "num" }, inr(sum(res.ledger, "billed"))), h("th", { class: "num" }, inr(res.payable_amount)), h("th", {}, ""))));
  const trace = h("div", { class: "hint" }, res.trace.map(t => h("div", {}, t)));
  const flags = res.flags.length ? res.flags.map(f => h("div", { class: "card" }, h("span", { class: "flag" }, f.code), " ", f.detail, " ", (f.evidence || []).slice(0, 4).map(e => link(e)))) : [h("p", { class: "muted" }, "No fraud or quality signals.")];
  const audit = h("div", { class: "audit" }, c.audit.map(a => h("details", { class: "jt-node", style: "margin:2px 0" }, h("summary", {}, h("b", {}, a.action), " · ", a.actor, " · ", new Date(a.ts * 1000).toLocaleString()), jsonTree(a.detail, { open: 1 }))));
  const chatlog = h("div", { class: "chat" }), q = h("input", { placeholder: "Ask about this claim…", style: "flex:1" });
  const ask = async () => { const text = q.value.trim(); if (!text) return; q.value = ""; chatlog.append(h("div", { class: "msg q" }, text)); try { const r = await api(`/api/claims/${encodeURIComponent(id)}/chat`, { method: "POST", body: JSON.stringify({ question: text }) }); chatlog.append(h("div", { class: "msg a" }, r.answer, h("div", { class: "hint" }, `understood as: ${r.intent.replace(/_/g, " ")} · answered by ${r.detail && r.detail.mode === "llm" ? "the AI model from this claim's pages, checked" : r.detail && r.detail.asked_model ? "the AI model, which did not find it in this claim" : r.detail && ["extractive", "unknown"].includes(r.detail.mode) ? "word search" : "the stored record and rules"} · ${(r.citations || []).map(x => x.clause ? "cl. " + x.clause : x.page != null ? "p." + x.page : "").filter(Boolean).join(", ")}`))); } catch (e) { chatlog.append(h("div", { class: "msg a flag" }, e.message)); } chatlog.scrollTop = 1e9; };
  q.addEventListener("keydown", e => e.key === "Enter" && ask());
  const examples = h("div", { class: "achips", style: "padding:0 0 10px" }, ["Why this decision?", "What is the bill gap?", "Any fraud signals?", "What if the room was 4000 per day?", "What does the policy say about waiting periods?", "Show the prescriptions", "Summarise this claim"]
    .map(x => h("button", { class: "achip", onclick: () => { q.value = x; ask(); } }, x)));
  const oc = res.outcome || { label: (res.payable_amount <= 0 ? "reject" : res.payable_amount >= (res.fields.total_billed || 0) ? "full" : "partial"), billed: res.fields.total_billed || 0, payable: res.payable_amount, deducted: (res.fields.total_billed || 0) - res.payable_amount, held: res.decision === "query", hold_reasons: [] };
  const byClause = {}; res.ledger.forEach(l => { const cut = l.billed - l.payable; if (cut > 0.005) (l.clauses.length ? l.clauses : ["-"]).forEach(cl => { const e = byClause[cl] = byClause[cl] || { cut: 0, lines: [] }; e.cut += cut / (l.clauses.length || 1); e.lines.push(l); }); });
  const tile = (l, v, cls) => h("div", { class: "tile " + (cls || "") }, h("div", { class: "v" }, v), h("div", { class: "l" }, l));
  const calcPanel = h("div", {},
    h("div", { class: "tiles" }, tile(split ? `Billed on ${billsOf.length} bills` : "Billed", inr(oc.billed)), tile("Deducted", inr(oc.deducted), oc.deducted > 0 ? "bad" : ""), tile("Payable", inr(oc.payable), "ok"), tile("Lines", res.ledger.length), tile("Clauses applied", Object.keys(byClause).length), tile("Rules version", res.rules_version)),
    Object.keys(byClause).length ? h("div", {}, h("h3", { class: "muted", style: "font-size:13px;text-transform:uppercase" }, "Where the money was deducted"), Object.entries(byClause).map(([cl, e]) => { const cite = res.citations.find(x => x.clause === cl); return h("details", { class: "ded" }, h("summary", {}, h("span", { class: "chip" }, "cl. " + cl), h("span", {}, e.lines.map(l => l.label).slice(0, 3).join(", ") + (e.lines.length > 3 ? ` +${e.lines.length - 3} more` : "")), h("span", { class: "amt" }, "− " + inr(e.cut))), h("div", { class: "body" }, cite ? h("div", {}, h("b", {}, cite.policy + ": "), cite.text) : "Clause text not available.", e.lines.map(l => h("div", { style: "margin-top:4px" }, l.label + ": billed " + inr(l.billed) + " → payable " + inr(l.payable) + ". " + (l.explanation || l.reason))))); })) : h("p", { class: "muted" }, "Nothing was deducted: every billed line is payable in full."),
    h("h3", { class: "muted", style: "font-size:13px;text-transform:uppercase;margin-top:12px" }, "Line by line"), ledger, booksPanel(res.reconciliation, show), clauseReview(res.clause_review),
    h("details", { class: "jt-sec" }, h("summary", {}, "Calculation trace"), trace),
    h("details", { class: "jt-sec" }, h("summary", {}, "Calculation as data"), jsonTree({ outcome: oc, ledger: res.ledger, citations: res.citations, trace: res.trace }, { open: 0 })));
  const panels = { "Policy calculation": calcPanel,
    Fields: h("div", { class: "card" }, h("div", { class: "kv" }, fieldRows)), Signals: h("div", {}, flags),
    Audit: h("div", { class: "card" }, audit), Copilot: h("div", { class: "card" }, chatlog, examples, h("div", { class: "row" }, q, h("button", { onclick: ask }, "Ask")), h("p", { class: "hint" }, "Answers are grounded in this claim only. What-if re-runs the rules engine; no model computes a number.")) };
  Object.assign(panels, extraPanels(id, show));
  const tabs = h("div", { class: "tabs" }), body = h("div");
  const pick = name => { tabs.replaceChildren(...Object.keys(panels).map(n => h("button", { class: n === name ? "on" : "", onclick: () => pick(n) }, n === "Signals" ? `Signals (${res.flags.length})` : n))); body.replaceChildren(panels[name]); };
  pick(res.flags.length ? "Signals" : "Policy calculation");
  // decision bar
  const outcomeDecision = { full: "approve", partial: "partial", reject: "reject", unknown: "query" }[oc.label];
  const sel = h("select", {}, ["approve", "partial", "reject", "query"].map(d => h("option", { value: d, selected: d === (c.final_decision || (res.decision === "query" ? outcomeDecision : res.decision)) }, d)));
  const amt = h("input", { type: "number", min: 0, value: c.final_payable ?? res.payable_amount, style: "width:110px", "aria-label": "Amount to pay" }), why = h("input", { placeholder: res.decision === "query" && !c.final_decision ? "Note or reason (required)" : "Reason (required for an override)", style: "flex:1;min-width:220px" }), msg = h("div", { class: "barmsg", role: "status" });
  const over = h("button", { onclick: () => send("override") });
  const confirm = h("button", { class: "primary", title: res.decision === "query" ? "Sends the claim back with your note. To pay or reject it instead, use Override." : "", onclick: () => send("approve") }, res.decision === "query" ? "Confirm query" : `Confirm ${DECISION_WORD[res.decision].toLowerCase()} · ${inr(res.payable_amount)}`);
  // A rejected claim pays nothing, so the amount follows the choice; the button says what it will do.
  const follow = changed => { const no = sel.value === "reject"; if (no) amt.value = 0; else if (changed) amt.value = (sel.value === "approve" && res.decision !== "approve" ? oc.billed : res.payable_amount) || ""; amt.disabled = no; over.textContent = "Override: " + sel.value;
    confirm.hidden = changed && sel.value !== res.decision; over.className = confirm.hidden ? "primary" : ""; };          // one clear button once another decision is picked
  sel.addEventListener("change", () => follow(true)); follow(false);
  const send = async (action) => { const all = [...bar.querySelectorAll("button")]; try { if (action === "override" && why.value.trim().length < 10) { why.focus(); throw new Error(`Write the reason first (at least 10 characters), then press "${over.textContent}".`); } if (action === "override" && ["approve", "partial"].includes(sel.value) && !(Number(amt.value) > 0)) { amt.focus(); throw new Error("Enter the amount to pay."); } if (action === "approve" && res.decision === "query" && why.value.trim().length < 10) { why.focus(); throw new Error("Write a note of what is still open (at least 10 characters), then confirm the query."); } msg.className = "barmsg"; msg.textContent = "Saving, and telling the policy core. This can take a few seconds…"; all.forEach(b => b.disabled = true); const r = await api(`/api/claims/${encodeURIComponent(id)}/decision`, { method: "POST", body: JSON.stringify({ action, decision: sel.value, payable_amount: Number(amt.value), reason: why.value }) }); msg.textContent = (r.overridden ? "Override recorded. " : "Decision confirmed. ") + (r.core ? "Core: " + r.core.state : ""); setTimeout(render, 700); } catch (e) { all.forEach(b => b.disabled = false); msg.textContent = e.message; msg.className = "barmsg flag"; } };
  const bar = h("div", { class: "bar" }, h("span", {}, "Recommended: ", decisionTag(res.decision), " ", h("span", { class: "pill" }, inr(res.payable_amount))), h("span", { class: "muted" }, res.reason),
    c.final_decision ? h("span", {}, "Final: ", badge(c.final_decision), " ", h("span", { class: "pill" }, inr(c.final_payable)), " by " + c.officer, decisionTrail(c)) : "",
    c.final_decision ? coreActions(c, id) : "", h("span", { class: "spacer" }), c.final_decision ? "" : confirm,
    sel, amt, why, over, msg);
  const shown = c.final_decision || res.decision; const cut = oc.billed - (c.final_payable ?? oc.payable);
  const banner = h("div", { class: "outcome d-" + shown }, mark(VERDICT_OF[shown], "", DECISION_WORD[shown]), h("div", {}, h("div", { class: "sub" }, c.final_decision ? "Decided by " + c.officer : "Recommended decision"), h("div", { class: "big" }, DECISION_WORD[shown])),
    h("div", {}, h("div", { class: "amt" }, oc.billed ? inr(c.final_payable ?? oc.payable) : "Amount not known", oc.billed ? h("span", { class: "muted" }, " of " + inr(oc.billed)) : ""), h("div", { class: "sub" }, cut > 0 ? inr(cut) + " not payable" : oc.billed ? "nothing deducted" : "")),
    c.final_decision ? "" : oc.held ? h("div", {}, h("span", { class: "badge b-held" }, "OFFICER MUST CHECK"), h("div", { class: "sub" }, (oc.hold_reasons.length ? oc.hold_reasons : [res.reason]).join(" · "))) : h("div", {}, h("span", { class: "badge b-approve" }, "READY"), h("div", { class: "sub" }, (res.person_needed || []).length ? "a person decides: " + res.person_needed.join("; ") : "no open questions")),
    h("div", { class: "sub" }, res.plan ? "plan " + res.plan : "plan ?"));
  const ask4 = (c.needs || []).length && !c.final_decision ? h("div", { class: "card needs" }, h("h3", {}, "I need your help with this claim"), h("ul", {}, c.needs.map(n => h("li", {}, n)))) : "";
  const orders = res.document_instructions || [];
  const warn = orders.length ? h("div", { class: "card needs", id: "doc-orders" }, h("h3", {}, "A document tries to instruct the software"), h("ul", {}, orders.map(o => h("li", {}, `Page ${o.page} ${o.meaning}: “${o.quote}” `, h("a", { class: "lnk", onclick: () => show(o.page - 1) }, "Open page")))),
    h("p", { class: "hint" }, "It had no effect: these lines were not sent to the AI model, and the claim is not decided automatically. Check whether the document is genuine.")) : "";
  v.append(banner, warn, ask4, h("p", {}, h("button", { onclick: () => { openId = null; render(); } }, "← Queue"), "  ", h("b", {}, id), h("span", { class: "muted" }, ` · ${res.fields.patient_name || ""} · ${res.plan || "plan ?"} · ${CARE[res.care] || res.claim_type}${res.care_reason ? " (" + res.care_reason + ")" : ""} · member data from ${res.member_source}`), networkPick(c, id)),
    h("div", { class: "grid" }, h("div", {}, h("div", { class: "card" }, h("h3", {}, "Source documents"), thumbs, wrap, h("p", { class: "hint" }, "Click any ↗ to jump to where a value was read.")), ), h("div", {}, tabs, body)), bar);
  show(0);
}
const dlg = $("#dlg");
$("#newclaim").onclick = () => dlg.showModal();
$("#uploadform").addEventListener("submit", async e => {
  if (e.submitter && e.submitter.value !== "go") return;
  e.preventDefault(); const form = new FormData($("#uploadform")), fd = new FormData(); $("#uploadmsg").textContent = "Uploading…";
  for (const k of ["policy_number", "claim_id"]) fd.append(k, form.get(k));
  if (form.get("network")) fd.append("network", form.get("network"));
  try { await attachFiles(fd, form.getAll("files"), p => { $("#uploadmsg").textContent = `Uploading… ${p}%`; }); await api("/api/claims", { method: "POST", body: fd }); dlg.close(); tab = "queue"; render(); } catch (err) { $("#uploadmsg").textContent = err.message; }
});
render();

// Setup notice: without the policy core the waiting period can't be verified, so claims are (safely) sent to "query".
(async () => {
  try {
    const j = await (await fetch("/health")).json();
    if (j.version && j.version !== "dev") $(".brand").append(" ", h("small", { class: "muted" }, j.version));
    if (j.core === "configured" || j.core_fallback !== "query") return;
    const b = h("div", { class: "banner" }, h("b", {}, "Policy core not connected. "),
      "Waiting periods can't be verified, so every claim lands in “query” even when the amounts are right. Put SOAP_URL, SOAP_USER and SOAP_PASSWORD from the brief in .env, or for a local demo set CORE_FALLBACK=assume_eligible, then restart.");
    $("#view").before(b);
  } catch (e) { /* offline or test harness */ }
})();
