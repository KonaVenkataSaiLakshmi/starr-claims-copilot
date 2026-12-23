"use strict";
// Agents at work: one claim's journey as messages between robots. Each robot is a real pipeline step and every message comes
// from /api/claims/{id}/agents, which is built from the claim's stored record. Nothing here is generated or simulated.
const VERDICTS = { ok: { mark: "✓", label: "Approve" }, no: { mark: "✕", label: "Reject" }, ask: { mark: "?", label: "Needs a closer look" } };
const VERDICT_OF = { approve: "ok", reject: "no", partial: "ask", query: "ask" };
const mark = (icon, cls, title) => h("span", { class: `mark mk-${icon} ${cls || ""}`, role: "img", "aria-label": title || VERDICTS[icon].label, title: title || VERDICTS[icon].label }, VERDICTS[icon].mark);
const verdictIcon = d => VERDICT_OF[d] ? mark(VERDICT_OF[d], "small", { approve: "Approve", reject: "Reject", partial: "Partial", query: "Investigate" }[d]) : "";
// The one way a decision is shown, on every screen: icon + word. It is the decision itself, never just the arithmetic.
const DECISION_WORD = { approve: "Approve", partial: "Partial", reject: "Reject", query: "Investigate" };
const decisionTag = d => DECISION_WORD[d] ? h("span", { class: "dtag" }, verdictIcon(d), h("span", { class: "badge b-" + d }, DECISION_WORD[d])) : h("span", { class: "muted" }, "-");
const ROBOT_COLOR = { intake: "#5b6b82", reader: "#3b7cff", member: "#0f8b8d", fraud: "#c2571a", rules: "#8a63d2", explainer: "#c13c7a", decision: "#2a7d8c", officer: "#1f7a4a" };
// What each robot carries, so they can be told apart without colour.
const ROBOT_TOOL = {
  intake: "M23 41h18v11H23z M23 41l9 7 9-7", reader: "M30 44a5 5 0 1 0 .1 0 M34 49l6 5", member: "M23 41h18v11H23z M27 45h4 M27 48h10", fraud: "M32 40l8 3v5c0 4-4 6-8 7-4-1-8-3-8-7v-5z",
  rules: "M25 40h14v14H25z M28 44h8 M28 48h2 M34 48h2 M28 51h2 M34 51h2", explainer: "M23 41h18v9H31l-4 4v-4h-4z", decision: "M32 40v13 M25 43h14 M25 43l-3 6h6z M39 43l-3 6h6z", officer: "M25 47l5 5 9-10",
};
function robot(id, size, person) {
  const c = ROBOT_COLOR[id], s = svg("svg", { viewBox: "0 0 64 64", width: size, height: size, "aria-hidden": "true", class: "bot" });
  const add = (tag, a) => s.append(svg(tag, a));
  if (id === "officer" && person !== false) {                 // a person decides: not drawn as a robot
    add("path", { d: "M12 58c0-13 9-19 20-19s20 6 20 19z", fill: c }); add("circle", { cx: 32, cy: 23, r: 13, fill: "#f0c9a4" });
    add("path", { d: "M18 21c0-11 7-15 14-15s14 4 14 15c-5-5-9-6-14-6s-9 1-14 6z", fill: "#3a2c22" });
    add("circle", { cx: 27, cy: 24, r: 1.7, fill: "#1b2430", class: "eye" }); add("circle", { cx: 37, cy: 24, r: 1.7, fill: "#1b2430", class: "eye" });
    add("path", { d: "M27 30q5 4 10 0", stroke: "#1b2430", "stroke-width": 1.6, fill: "none" });
    return s;
  }
  add("path", { d: "M32 11V5", stroke: c, "stroke-width": 2.5 }); add("circle", { cx: 32, cy: 5, r: 3, fill: c, class: "antenna" });
  add("rect", { x: 8, y: 18, width: 5, height: 9, rx: 2, fill: c }); add("rect", { x: 51, y: 18, width: 5, height: 9, rx: 2, fill: c });
  add("rect", { x: 13, y: 11, width: 38, height: 23, rx: 7, fill: c }); add("rect", { x: 18, y: 16, width: 28, height: 13, rx: 5, fill: "#10151c" });
  add("circle", { cx: 26, cy: 22.5, r: 3, fill: "#8ff0ff", class: "eye" }); add("circle", { cx: 38, cy: 22.5, r: 3, fill: "#8ff0ff", class: "eye" });
  add("rect", { x: 16, y: 37, width: 32, height: 21, rx: 6, fill: c }); add("rect", { x: 9, y: 39, width: 5, height: 13, rx: 2.5, fill: c }); add("rect", { x: 50, y: 39, width: 5, height: 13, rx: 2.5, fill: c });
  add("path", { d: ROBOT_TOOL[id] || "", stroke: "#fff", "stroke-width": 1.8, fill: "none", "stroke-linejoin": "round", "stroke-linecap": "round" });
  return s;
}

function agentsCard() {
  const calm = matchMedia("(prefers-reduced-motion: reduce)").matches, BEAT = 1100;
  let chosen = null, shown = null, sig = "", only = null, data = null, visible = 0, beat = null, busy = false, recent = [];
  const pickBox = h("select", { "aria-label": "Claim to follow", onchange: () => { chosen = pickBox.value || null; only = null; load(true); } });
  const again = h("button", { onclick: () => { only = null; play(0); } }, "Replay");
  const stage = h("div", { class: "stage" }), log = h("div", { class: "talk", role: "log", "aria-label": "Messages between agents" }), result = h("div", { class: "verdict" }), about = h("p", { class: "hint" });
  const el = h("div", { class: "card wide agents" }, h("div", { class: "row" }, h("h3", { style: "margin:0" }, "Agents at work"), h("span", { class: "spacer" }), pickBox, again), about, stage, h("div", { class: "agrid" }, log, result));

  const openClaim = () => { openId = shown; render(); };
  function receipt(r) {
    if (r.kind === "page") return h("a", { class: "receipt", href: `/api/claims/${encodeURIComponent(shown)}/pages/${r.page}/image`, target: "_blank", rel: "noopener", title: r.text ? "Read as: " + r.text : "Open the page" }, "🧾 " + r.label);
    return r.text && r.kind === "clause" ? h("details", { class: "receipt" }, h("summary", {}, "§ " + r.label), r.text) : h("span", { class: "receipt", title: r.text }, r.label + (r.text ? " · " + r.text : ""));
  }
  const nameOf = id => (data.agents.find(a => a.id === id) || {}).name || id;
  function bubble(m, fresh) {
    return h("div", { class: "say s-" + m.state + (fresh && !calm ? " fresh" : "") }, robot(m.from, 34, !data.auto), h("div", { class: "balloon", style: `border-left-color:${ROBOT_COLOR[m.from]}` },
      h("div", { class: "who2" }, h("b", {}, nameOf(m.from)), " to " + nameOf(m.to), VERDICTS[m.state] ? mark(m.state, "small") : ""), m.text, m.receipts.length ? h("div", { class: "receipts" }, m.receipts.map(receipt)) : ""));
  }
  function draw(fresh) {
    const msgs = data.messages.slice(0, visible), last = msgs[msgs.length - 1], done = visible >= data.messages.length;
    const spoke = new Set(msgs.map(m => m.from)), working = done ? data.active : last && last.to;
    stage.replaceChildren(...data.agents.map(a => {
      const mine = msgs.filter(m => m.from === a.id).pop(), now = a.id === working;
      const state = now ? (a.id === "officer" ? "waiting for you" : done ? (a.id === "intake" ? "waiting…" : "working…") : "receiving") : spoke.has(a.id) ? (a.seconds != null ? a.seconds + " s" : "done") : "idle";
      return h("button", { class: "agent" + (now ? " now" : "") + (spoke.has(a.id) ? " spoke" : "") + (only === a.id ? " only" : ""), title: a.job, "aria-pressed": String(only === a.id), onclick: () => { only = only === a.id ? null : a.id; draw(false); } },
        h("span", { class: "face" }, robot(a.id, 58, !data.auto), mine && VERDICTS[mine.state] ? mark(mine.state, "tiny") : ""), h("b", {}, a.name), h("span", { class: "hint" }, state));
    }));
    const chosenAgent = only && data.agents.find(a => a.id === only), list = only ? msgs.filter(m => m.from === only || m.to === only) : msgs;
    about.textContent = chosenAgent ? `${chosenAgent.name}: ${chosenAgent.job}. Showing only its messages; click it again for all.` : "Each robot is one step of the pipeline. Messages come from the claim's stored record. Click a robot to see only its messages.";
    log.replaceChildren(...(list.length ? list.map((m, i) => bubble(m, fresh && i === list.length - 1)) : [h("p", { class: "muted" }, "No messages from this agent yet.")]));
    const p = data.progress;
    if (done && data.active && data.status !== "ready") log.append(h("div", { class: "say" }, robot(data.active, 34), h("div", { class: "balloon typing" }, (data.active === "intake" ? "Waiting in the queue for the Reader" : `${nameOf(data.active)} is working`) + (data.active === "reader" && p && p.total > 1 ? ` (${p.done} of ${p.total})` : ""), h("i"), h("i"), h("i"))));
    if (fresh) log.scrollTop = log.scrollHeight;
    const v = done && data.verdict;
    result.replaceChildren(...(v ? [mark(v.icon, "huge", v.label), h("div", { class: "big" }, v.label), h("div", {}, v.text), h("div", { class: "hint" }, v.by === "copilot" ? "Recommended. A person decides." : v.by === "system" ? "" : (data.auto ? "Decided automatically by the " : "Decided by ") + v.by),
      data.needs.length && v.by !== "copilot" && v.by !== "system" ? "" : data.needs.length ? h("div", { class: "needs" }, h("b", {}, "I need to know"), h("ul", {}, data.needs.map(n => h("li", {}, n)))) : "", h("button", { class: "primary", onclick: openClaim }, "Open claim")]
      : [h("div", { class: "hint" }, data.status === "ready" || data.status === "failed" ? "Following the messages…" : "No verdict yet. The agents are still working.")]));
  }
  function play(from) {
    clearTimeout(beat);
    visible = calm ? data.messages.length : Math.max(1, from);
    const tick = () => { draw(true); if (visible < data.messages.length && el.isConnected) beat = setTimeout(() => { visible++; tick(); }, BEAT); };
    tick();
  }
  async function load(restart) {
    const id = chosen || (recent.find(unfinished) || recent[0] || {}).claim_id;
    if (!id || busy) return;
    busy = true;
    try {
      const d = await api(`/api/claims/${encodeURIComponent(id)}/agents`), was = data, same = shown === id && !restart;
      data = d; shown = id; if (pickBox.value !== id) pickBox.value = id;
      if (!same) { only = null; play(1); }
      else if (d.messages.length > was.messages.length) play(was.messages.length + 1);     // the claim has moved on: continue from there
      else { if (visible > d.messages.length) visible = d.messages.length; if (visible >= d.messages.length) draw(false); }
    } catch (e) { if (!data) log.replaceChildren(h("p", { class: "flag" }, e.message)); } finally { busy = false; }
  }
  return { el, update(rows) {
    recent = rows || [];
    if (!recent.length) { stage.replaceChildren(); about.textContent = ""; again.hidden = pickBox.hidden = true; return log.replaceChildren(h("p", { class: "muted" }, "No claims yet. Use New claim, and the agents will show each step here.")); }
    again.hidden = pickBox.hidden = false;
    const next = JSON.stringify([chosen, recent]);
    if (next === sig && !recent.some(unfinished)) return;      // nothing changed: leave the animation and any open receipt alone
    sig = next;
    const names = recent.map(r => [r.claim_id, `${r.claim_id} · ${r.patient || r.step || r.status}`]), opts = [...pickBox.options];
    if (names.length === opts.length && names.every(([id], i) => opts[i].value === id)) names.forEach(([, t], i) => { opts[i].textContent = t; });      // same claims: fresh labels, even while the list is open
    else if (document.activeElement !== pickBox) { pickBox.replaceChildren(...names.map(([id, t]) => h("option", { value: id }, t))); if (shown) pickBox.value = shown; }
    // Follow the claim being processed; once it is finished stay on it instead of jumping away.
    if (!chosen && shown && !recent.some(unfinished) && recent.some(r => r.claim_id === shown)) { const keep = shown; chosen = keep; load(false).finally(() => { chosen = null; }); } else load(false);
  } };
}
