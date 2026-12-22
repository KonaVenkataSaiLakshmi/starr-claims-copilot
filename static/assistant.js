"use strict";
// Officer assistant drawer: skills-based, scoped to the patient/claim you name, remembers the focus for follow-ups.
(function () {
  let sid = sessionStorage.getItem("asst_sid"), open = false;
  const log = h("div", { class: "alog" }), input = h("input", { placeholder: "e.g. “show lalitha's reports”, then “and her fraud flags?”", "aria-label": "Ask the assistant" });
  const focus = h("div", { class: "afocus" }), note = h("div", { class: "hint anote" });
  const chips = h("div", { class: "achips" });
  const drawer = h("aside", { class: "adrawer", hidden: true },
    h("div", { class: "ahead" }, h("b", {}, "Assistant"), h("span", { class: "spacer" }), h("button", { title: "Forget this conversation", onclick: reset }, "New"), h("button", { onclick: toggle, "aria-label": "Close" }, "×")),
    focus, log, chips, note, h("div", { class: "arow" }, input, h("button", { class: "primary", onclick: () => ask() }, "Ask")));
  const fab = h("button", { class: "afab primary", onclick: toggle }, "Assistant");
  document.body.append(drawer, fab);
  function toggle() { open = !open; drawer.hidden = !open; if (open) { input.focus(); if (!log.children.length) say("a", "Name a patient or a claim id, then ask for their report, calculation, fraud flags, audit, confidence or receipts. Type “help” for everything I can do. I only open the claim you name."); } }
  function say(role, text) { const d = h("div", { class: "amsg " + role }, text); log.append(d); log.scrollTop = 1e9; return d; }
  async function reset() { if (sid) { try { await api("/api/assistant/" + sid, { method: "DELETE" }); } catch (e) {} } sid = null; sessionStorage.removeItem("asst_sid"); log.replaceChildren(); focus.replaceChildren(); chips.replaceChildren(); note.textContent = ""; }
  async function ask(t) {
    const text = (t ?? input.value).trim(); if (!text) return; input.value = "";
    say("q", text); const wait = say("a", "…"); if (!officer()) note.textContent = "Not signed in: lookups are logged as “guest”. Enter your name (top right) to be recorded by name; it is required to approve or override.";
    try {
      const r = await api("/api/assistant", { method: "POST", body: JSON.stringify({ text, session_id: sid }) });
      sid = r.session_id; sessionStorage.setItem("asst_sid", sid); wait.textContent = r.answer;
      focus.replaceChildren(...(r.focus.length ? [h("span", { class: "hint" }, "Focus: ")] : []), ...r.focus.map(f => h("a", { class: "fchip", onclick: () => { openId = f.claim_id; render(); } }, `${f.claim_id} · ${f.patient || "?"}`)));
      for (const s of r.sources.filter(s => s.url)) wait.append(h("div", {}, h("a", { class: "lnk", onclick: () => openWithAuth(s.url).catch(e => alert(e.message)) }, "Open " + s.type)));
      chips.replaceChildren(...r.followups.map(f => h("button", { class: "achip", onclick: () => ask(f) }, f)));
      note.textContent = `Loaded: ${r.retrieved.claims.length ? r.retrieved.claims.join(", ") : "nothing"}${r.retrieved.sections.length ? " (" + r.retrieved.sections.join(", ") + ")" : ""} · memory ${r.context.turns_kept} turn(s), ~${r.context.approx_tokens} tokens`;
    } catch (e) { wait.textContent = e.message; wait.classList.add("flag"); }
  }
  input.addEventListener("keydown", e => e.key === "Enter" && ask());
})();
