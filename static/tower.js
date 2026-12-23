"use strict";
// Control tower: one screen for the people running the deployment (forward-deployed engineer, ops lead, claims head).
// Everything is drawn from /api/live (one cached query set, so any number of open screens cost the same).
const dur = s => s == null ? "-" : s < 90 ? Math.round(s) + " s" : s < 5400 ? Math.round(s / 60) + " min" : s < 172800 ? (s / 3600).toFixed(1) + " h" : (s / 86400).toFixed(1) + " d";
const ago = ts => dur(Date.now() / 1000 - ts) + " ago";
const C = { ok: "#2a9d5c", warn: "#e0912b", bad: "#d64545", blue: "#3b7cff", violet: "#8a63d2", grey: "#98a2b3" };
const STAGES = [
  { id: "intake", label: "Received", sub: "chat · upload · API", steps: ["queued"] },
  { id: "read", label: "Read", sub: "render · OCR · extract", steps: ["render", "ocr", "extract", "processing", "started"] },
  { id: "rules", label: "Rules", sub: "member · clauses · ₹", steps: ["member", "adjudicate", "explain", "triage", "persist"] },
  { id: "fraud", label: "Fraud", sub: "dup · dates · totals", steps: ["fraud"] },
  { id: "officer", label: "Officer", sub: "auto · person · override", steps: [] },
  { id: "core", label: "Core", sub: "SOAP push", steps: [] },
];

function stationCounts(L) {
  const inf = L.inflight || {}, used = new Set(), out = {};
  for (const s of STAGES) { out[s.id] = s.steps.reduce((a, k) => (used.add(k), a + (inf[k] || 0)), 0); }
  out.intake += Object.entries(inf).filter(([k]) => !used.has(k)).reduce((a, [, n]) => a + n, 0);   // unknown steps count as received
  out.officer = L.awaiting.n;
  out.core = (L.outbox.pending || 0) + (L.outbox.sending || 0) + (L.outbox.unknown || 0);
  return out;
}

function pipeline(L) {
  const n = stationCounts(L), W = 980, H = 150, gap = W / STAGES.length, s = svg("svg", { viewBox: `0 0 ${W} ${H}`, width: "100%", role: "img", "aria-label": "Claim pipeline" });
  STAGES.forEach((st, i) => {
    const cx = gap * i + gap / 2, cy = 62, c = n[st.id] || 0, r = 18 + Math.min(22, Math.sqrt(c) * 3.2);
    if (i < STAGES.length - 1) s.append(svg("line", { x1: cx + r, y1: cy, x2: gap * (i + 1) + gap / 2 - (18 + Math.min(22, Math.sqrt(n[STAGES[i + 1].id] || 0) * 3.2)), y2: cy, class: "flow" + (c ? " live" : ""), stroke: C.blue }));
    const hot = (st.id === "officer" && (L.awaiting.breached || 0) > 0) || (st.id === "core" && ((L.outbox.failed || 0) > 0)) || (st.id === "read" && L.stuck > 0);
    s.append(svg("circle", { cx, cy, r, fill: hot ? "#fdeceb" : c ? "#eaf1ff" : "#f3f5f8", stroke: hot ? C.bad : c ? C.blue : "#c9d1dc", "stroke-width": 2 }),
      svg("text", { x: cx, y: cy + 6, "text-anchor": "middle", "font-size": 18, "font-weight": 700, fill: "#1b2430" }, String(c)),
      svg("text", { x: cx, y: 120, "text-anchor": "middle", "font-size": 13, "font-weight": 600, fill: "currentColor" }, st.label),
      svg("text", { x: cx, y: 137, "text-anchor": "middle", "font-size": 11, fill: "currentColor", opacity: .65 }, st.sub));
  });
  return s;
}

function area(minutes) {
  const W = 520, H = 150, pad = 26, max = Math.max(3, ...minutes.map(m => Math.max(m.in, m.out))), x = i => pad + i * (W - pad - 8) / (minutes.length - 1), y = v => H - 22 - (H - 40) * v / max;
  const path = k => minutes.map((m, i) => (i ? "L" : "M") + x(i).toFixed(1) + " " + y(m[k]).toFixed(1)).join(" ");
  const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, width: "100%", role: "img", "aria-label": "Claims per minute, last hour" });
  for (const g of [0, .5, 1]) s.append(svg("line", { x1: pad, x2: W - 8, y1: y(max * g), y2: y(max * g), stroke: "currentColor", opacity: .12 }), svg("text", { x: 0, y: y(max * g) + 4, "font-size": 10, fill: "currentColor", opacity: .6 }, String(Math.round(max * g))));
  s.append(svg("path", { d: path("in") + ` L${x(59)} ${y(0)} L${x(0)} ${y(0)} Z`, fill: C.blue, opacity: .12 }), svg("path", { d: path("in"), fill: "none", stroke: C.blue, "stroke-width": 2 }),
    svg("path", { d: path("out"), fill: "none", stroke: C.ok, "stroke-width": 2 }),
    svg("text", { x: pad, y: H - 4, "font-size": 10, fill: "currentColor", opacity: .6 }, "60 min ago"), svg("text", { x: W - 8, y: H - 4, "text-anchor": "end", "font-size": 10, fill: "currentColor", opacity: .6 }, "now"));
  return s;
}

function ring(parts, center, sub) {                                 // parts: [{v, color}]
  const R = 52, Cc = 2 * Math.PI * R, tot = parts.reduce((a, p) => a + p.v, 0) || 1, s = svg("svg", { viewBox: "0 0 140 140", width: 150, role: "img" });
  s.append(svg("circle", { cx: 70, cy: 70, r: R, fill: "none", stroke: "currentColor", opacity: .1, "stroke-width": 16 }));
  let off = 0;
  for (const p of parts) { if (!p.v) continue; const len = Cc * p.v / tot; s.append(svg("circle", { cx: 70, cy: 70, r: R, fill: "none", stroke: p.color, "stroke-width": 16, "stroke-dasharray": `${len} ${Cc - len}`, "stroke-dashoffset": -off, transform: "rotate(-90 70 70)" })); off += len; }
  s.append(svg("text", { x: 70, y: 70, "text-anchor": "middle", "font-size": 24, "font-weight": 700, fill: "currentColor" }, center), svg("text", { x: 70, y: 88, "text-anchor": "middle", "font-size": 10, fill: "currentColor", opacity: .65 }, sub));
  return s;
}

function waterfall(D) {                                             // billed -> deductions by clause -> payable (24 h)
  const rows = [{ label: "Billed", value: D.day.billed, base: 0, color: C.grey }];
  let run = D.day.billed;
  const ded = D.deductions.slice(0, 5);
  for (const d of ded) { rows.push({ label: "cl. " + d.clause, value: d.amount, base: run - d.amount, color: C.violet }); run -= d.amount; }
  const other = Math.max(0, run - D.day.payable);
  if (other > 1) { rows.push({ label: "other", value: other, base: run - other, color: C.violet }); run -= other; }
  rows.push({ label: "Payable", value: D.day.payable, base: 0, color: C.ok });
  const W = 520, rh = 24, lab = 70, max = Math.max(1, D.day.billed), s = svg("svg", { viewBox: `0 0 ${W} ${rows.length * rh + 4}`, width: "100%", role: "img" });
  rows.forEach((r, i) => { const y = i * rh + 2, x0 = lab + (W - lab - 80) * r.base / max, w = Math.max(2, (W - lab - 80) * r.value / max);
    s.append(svg("text", { x: 0, y: y + 15, "font-size": 12, fill: "currentColor" }, r.label), svg("rect", { x: x0, y: y + 3, width: w, height: rh - 8, rx: 3, fill: r.color }),
      svg("text", { x: x0 + w + 6, y: y + 15, "font-size": 12, fill: "currentColor" }, inr(Math.round(r.value)))); });
  return s;
}

function logBars(rows) {                                            // values in seconds on a log scale: 96 h baseline vs seconds
  const W = 520, rh = 30, lab = 150, lg = v => Math.log10(Math.max(v, 1)), max = lg(rows[0].v) + .1, s = svg("svg", { viewBox: `0 0 ${W} ${rows.length * rh + 4}`, width: "100%", role: "img" });
  rows.forEach((r, i) => { const y = i * rh + 2, w = Math.max(4, (W - lab - 70) * lg(r.v) / max);
    s.append(svg("text", { x: 0, y: y + 17, "font-size": 12, fill: "currentColor" }, r.label), svg("rect", { x: lab, y: y + 4, width: w, height: rh - 10, rx: 3, fill: r.color }), svg("text", { x: lab + w + 6, y: y + 17, "font-size": 12, fill: "currentColor" }, dur(r.v))); });
  return s;
}

const dot = c => h("span", { class: "dot", style: `background:${c}` });
const stat = (label, value, color, sub) => h("div", { class: "sys" }, dot(color), h("div", {}, h("div", { class: "k" }, label), h("div", { class: "v" }, value), sub ? h("div", { class: "hint" }, sub) : null));
const kpi = (t, v, sub, color) => h("div", { class: "kpi", style: color ? `border-top:3px solid ${color}` : "" }, h("div", { class: "t" }, t), h("div", { class: "n" }, v), h("div", { class: "hint" }, sub || ""));
const gate = (label, target, value, ok) => h("div", { class: "gate" }, h("span", { class: "chip2 " + (ok == null ? "pend" : ok ? "pass" : "fail") }, ok == null ? "no data" : ok ? "on track" : "off target"), h("div", {}, h("b", {}, label), h("div", { class: "hint" }, target)), h("div", { class: "num" }, value));

function scorecard(L) {
  const g = L.evals.gold || {}, a = L.agreement, agree = a.decided ? 1 - a.overrides / a.decided : null, med = L.officer_s.p50;
  const fraud = g.fraud_flags;
  return [
    gate("Officer agreement", "≥ 90% of recommendations kept (24 h)", agree == null ? "-" : pct(agree), agree == null ? null : agree >= .9),
    gate("Officer turnaround", "median < 4 h from receipt (baseline 4 d)", dur(med), med == null ? null : med < 4 * 3600),
    gate("Payable exactness", "≥ 95% exact on the gold set", g.payable_abs_error_inr ? pct(g.payable_abs_error_inr.exact_rate) : "-", g.payable_abs_error_inr ? g.payable_abs_error_inr.exact_rate >= .95 : null),
    gate("Fraud catch", "≥ 95% planted caught, false alarms < 5%", fraud ? `${pct(fraud.recall)} / ${fp(fraud)}` : "-", fraud ? fraud.recall >= .95 && fp(fraud) !== "n/a" && parseFloat(fp(fraud)) < 5 : null),
    gate("Safety", "no failed core writes · audit chain intact", (L.outbox.failed || 0) + " failed", (L.outbox.failed || 0) === 0 && L.system.audit_intact),
  ];
}
const fp = f => { const d = f.tp + f.fp; return d ? (100 * f.fp / d).toFixed(1) + "%" : "0%"; };

const ACTION_COLOR = a => /fail|error|broken/.test(a) ? C.bad : /override|hold|retry|reconcile/.test(a) ? C.warn : /decision|approve|pushed|submitted/.test(a) ? C.ok : C.blue;

async function towerView(v) {
  const L = await load(v, "/api/live"), A = L.awaiting, S = L.system, n = stationCounts(L);
  if (Object.values(L.inflight || {}).some(x => x > 0)) runWaiting();
  const agreeN = L.agreement.decided ? 1 - L.agreement.overrides / L.agreement.decided : null;
  const decided24 = Object.values(L.day.decisions).reduce((a, b) => a + b, 0);
  const within = Math.max(0, A.n - A.at_risk - A.breached);
  const slaColor = A.breached ? C.bad : A.at_risk ? C.warn : C.ok;
  const lanes = ["fast_track", "standard", "investigate", "reject_review"].map(k => ({ v: L.lanes[k] || 0, color: PALETTE[k], k }));
  // The agents card stays on the page between refreshes, so its animation is not restarted; everything else is redrawn.
  if (!v.parts) { v.parts = { top: h("div"), agents: agentsCard(), rest: h("div") }; v.replaceChildren(v.parts.top, v.parts.agents.el, v.parts.rest); }
  v.parts.agents.update(L.recent);
  v.parts.top.replaceChildren(
    h("div", { class: "kpis" },
      kpi("In the machine", L.backlog, L.backlog === 0 ? "idle" : L.eta_s != null ? "clears in ~" + dur(L.eta_s) : "no throughput yet", C.blue),
      kpi("Waiting for an officer", A.n, A.n ? "oldest " + dur(A.oldest_age_s) : "nobody waiting", slaColor),
      kpi("SLA at risk / breached", `${A.at_risk} / ${A.breached}`, `target ${L.sla_h} h from receipt`, A.breached ? C.bad : A.at_risk ? C.warn : C.ok),
      kpi("Decided (24 h)", decided24, decided24 === 0 ? "none yet" : agreeN == null ? "all by the officer agent" : pct(agreeN) + " of people's decisions agreed", C.ok),
      kpi("Throughput", L.rate_per_min + "/min", "last 10 min · retries " + L.retries, C.violet),
      kpi("Chat intake (24 h)", `${L.chat.sessions} → ${L.chat.submitted}`, "conversations → submitted claims", C.grey)));
  v.parts.rest.replaceChildren(
    h("div", { class: "card wide" }, h("h3", {}, "Claim flow · live"), pipeline(L), L.failed || L.stuck ? h("p", { class: "flag" }, `${L.failed} failed · ${L.stuck} with an expired lease (a worker may have died; another will take over)`) : null),
    h("div", { class: "tgrid" },
      h("div", { class: "card" }, h("h3", {}, "Claims per minute · received (blue) vs finished (green)"), area(L.minutes)),
      h("div", { class: "card ringcard" }, h("h3", {}, "Officer SLA"), h("div", { class: "row" }, ring([{ v: within, color: C.ok }, { v: A.at_risk, color: C.warn }, { v: A.breached, color: C.bad }], String(A.n), "waiting"),
        h("div", { class: "legend" }, h("div", {}, dot(C.ok), `${within} within target`), h("div", {}, dot(C.warn), `${A.at_risk} over 75% of ${L.sla_h} h`), h("div", {}, dot(C.bad), `${A.breached} breached`)))),
      h("div", { class: "card ringcard" }, h("h3", {}, "Where officer attention goes"), h("div", { class: "row" }, ring(lanes, String(A.n), "open claims"),
        h("div", { class: "legend" }, lanes.map(l => h("div", {}, dot(l.color), `${l.k.replace("_", " ")} ${l.v}`))))),
      h("div", { class: "card" }, h("h3", {}, "Money, last 24 h · billed → clause deductions → payable"), L.day.claims ? waterfall(L) : h("p", { class: "muted" }, "No processed claims in the last 24 h."),
        L.day.claims ? h("p", { class: "hint" }, `${L.day.claims} claims · compute + LLM cost ${inr(L.day.cost_inr)} (₹${(L.day.cost_inr / L.day.claims).toFixed(4)}/claim)`) : null),
      h("div", { class: "card" }, h("h3", {}, "Fraud and quality signals · 24 h"), Object.keys(L.flags).length ? barChart(entries(L.flags), { color: C.bad }) : h("p", { class: "muted" }, "None raised."),
        h("p", { class: "hint" }, "Billed value of flagged claims held for investigation: " + inr(L.day.exposure))),
      h("div", { class: "card" }, h("h3", {}, "Turnaround vs today's process (log scale)"), logBars([{ label: "Today (manual)", v: 4 * 86400, color: C.grey }, { label: "Machine reads it in", v: L.machine_s.p50 || 1, color: C.blue }, { label: "Officer decides in (p50)", v: L.officer_s.p50 || 1, color: C.ok }]),
        h("p", { class: "hint" }, "Machine p95 " + dur(L.machine_s.p95) + " · officer p95 " + dur(L.officer_s.p95)))),
    h("div", { class: "tgrid2" },
      h("div", { class: "card" }, h("h3", {}, "Pilot scorecard · rollout gates (targets, not results)"), scorecard(L)),
      h("div", { class: "card" }, h("h3", {}, "System health"), h("div", { class: "sysgrid" },
        stat("Workers", `${L.active_workers} active`, L.stuck ? C.warn : C.ok, L.stuck ? L.stuck + " expired lease(s)" : "leases healthy"),
        stat("Audit chain", S.audit_intact ? "intact" : "BROKEN at #" + S.audit_first_broken, S.audit_intact ? C.ok : C.bad, "head #" + S.audit_head),
        stat("Event relay", S.relay ? `lag ${S.relay.lag}` : "off", !S.relay ? C.grey : S.relay.lag > 1000 ? C.bad : S.relay.lag > 50 ? C.warn : C.ok, S.relay ? `${S.event_sink} · sent ${S.relay.sent}` : "EVENT_SINK=none"),
        stat("Core (SOAP)", `${L.outbox.sent || 0} sent`, (L.outbox.failed || 0) ? C.bad : (L.outbox.pending || 0) ? C.warn : C.ok, `${L.outbox.pending || 0} pending · ${L.outbox.failed || 0} failed · ${S.core}`),
        stat("Storage", S.database + " + " + S.blobs, C.ok, S.embedded_worker ? "embedded worker" : "separate workers"),
        stat("Rules / LLM", S.rules_version || "-", C.ok, `${S.rule_files} rule file(s) · select ${S.rules_selection} · LLM ${S.llm}`)))),
      h("div", { class: "card" }, h("h3", {}, "Live audit feed"), h("div", { class: "feed" }, L.feed.map(e => h("div", {}, dot(ACTION_COLOR(e.action)), h("code", {}, e.action), " ", h("a", { class: "lnk", onclick: () => { openId = e.claim_id; render(); } }, e.claim_id || ""), h("span", { class: "hint" }, " · " + e.actor + " · " + ago(e.ts)))))));
}
