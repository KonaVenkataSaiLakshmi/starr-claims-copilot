"use strict";
// Officer chatbot drawer: skills-based, scoped to the patient/claim you name, remembers the focus for follow-ups.
(function () {
  let sid = sessionStorage.getItem("asst_sid"), open = false;
  const log = h("div", { class: "alog" }), input = h("input", { placeholder: "e.g. “show lalitha's reports”, then “and her fraud flags?”", "aria-label": "Ask the officer chatbot" });
  const focus = h("div", { class: "afocus" }), note = h("div", { class: "hint anote" });
  const chips = h("div", { class: "achips" });
  const past = Chats.panel({ kinds: ["assistant"], isCurrent: c => c.id === sid, onNew: () => { fresh(); past.el.parentNode.hidden = true; input.focus(); }, onOpen: c => openChat(c.id),
    onDelete: async c => { await api(`/api/assistant/${c.id}?forget=true`, { method: "DELETE" }); if (c.id === sid) fresh(); } });
  const pastBox = h("div", { class: "apast", hidden: true }, past.el);
  const drawer = h("aside", { class: "adrawer", hidden: true },
    h("div", { class: "ahead" }, h("b", {}, "Officer chatbot"), h("span", { class: "spacer" }), h("button", { title: "Earlier chats", onclick: () => { pastBox.hidden = !pastBox.hidden; past.refresh(); } }, "History"), h("button", { title: "Start a new chat; this one stays in History", onclick: () => { fresh(); pastBox.hidden = true; input.focus(); } }, "New"), h("button", { onclick: toggle, "aria-label": "Close" }, "×")),
    pastBox, focus, log, chips, note, h("div", { class: "arow" }, input, h("button", { class: "primary", onclick: () => ask() }, "Ask")));
  const fab = h("button", { class: "afab primary", onclick: toggle }, "Officer chatbot");
  document.body.append(drawer, fab);
  function toggle() { open = !open; drawer.hidden = !open; if (open) { input.focus(); if (!log.children.length) sid ? openChat(sid) : hello(); } }
  function preview(s) {                                               // the page as a large picture; Esc or a click closes it
    const d = h("dialog", { class: "apreview", onclick: () => d.close(), onclose: () => d.remove() }, h("b", {}, `${s.claim} · page ${s.page} · ${s.label}`), h("img", { src: s.image, alt: `Page ${s.page}, ${s.label}` }));
    document.body.append(d); d.showModal();
  }
  function hello() { say("a", "Name a patient or a claim id, then ask for their report, calculation, fraud flags, audit, confidence or receipts. Type “help” for everything I can do. I only open the claim you name."); }
  function say(role, text) { const d = h("div", { class: "amsg " + role }, text); log.append(d); log.scrollTop = 1e9; return d; }
  function clear() { log.replaceChildren(); focus.replaceChildren(); chips.replaceChildren(); note.textContent = ""; }
  function fresh() { sid = null; sessionStorage.removeItem("asst_sid"); clear(); hello(); }
  const showFocus = list => focus.replaceChildren(...(list.length ? [h("span", { class: "hint" }, "Focus: ")] : []), ...list.map(f => h("a", { class: "fchip", onclick: () => { openId = f.claim_id; render(); } }, `${f.claim_id} · ${f.patient || "?"}`)));
  async function openChat(id) {
    try {
      const c = await api(`/api/assistant/${id}/history`);
      sid = id; sessionStorage.setItem("asst_sid", id); clear(); pastBox.hidden = true;
      c.messages.forEach(m => { say("q", m.q); say("a", m.a); }); showFocus(c.focus); if (!Chats.get("assistant", id) && c.messages.length) Chats.touch("assistant", id, c.messages[0].q, c.updated * 1000);
    } catch (e) {
      if (/expired|deleted/.test(e.message)) { Chats.drop("assistant", id); past.refresh(); if (id === sid) fresh(); else alert("This chat has expired or was deleted."); }
      else if (log.children.length) alert(e.message); else say("a", e.message + ". Use New to start another chat.");
    }
  }
  async function ask(t) {
    const text = (t ?? input.value).trim(); if (!text) return; input.value = "";
    say("q", text); const wait = say("a", "…"); if (!officer()) note.textContent = "Not signed in: lookups are logged as “guest”. Enter your name (top right) to be recorded by name; it is required to approve or override.";
    try {
      const r = await api("/api/assistant", { method: "POST", body: JSON.stringify({ text, session_id: sid }) });
      sid = r.session_id; sessionStorage.setItem("asst_sid", sid); Chats.touch("assistant", sid, Chats.get("assistant", sid) ? null : text); wait.textContent = r.answer;
      showFocus(r.focus);
      const pics = r.sources.filter(s => s.image);
      if (pics.length) wait.append(h("div", { class: "athumbs" }, pics.map(s => h("button", { class: "athumb", title: `Preview page ${s.page}: ${s.label}`, onclick: () => preview(s) }, h("img", { src: s.image, alt: `Page ${s.page}, ${s.label}`, loading: "lazy" }), h("span", {}, `p.${s.page} ${s.label}`)))));
      for (const s of r.sources.filter(s => s.url)) wait.append(h("div", {}, h("a", { class: "lnk", onclick: () => openWithAuth(s.url).catch(e => alert(e.message)) }, "Open " + s.type)));
      chips.replaceChildren(...r.followups.map(f => h("button", { class: "achip", onclick: () => ask(f) }, f)));
      note.textContent = `Loaded: ${r.retrieved.claims.length ? r.retrieved.claims.join(", ") : "nothing"}${r.retrieved.sections.length ? " (" + r.retrieved.sections.join(", ") + ")" : ""} · memory ${r.context.turns_kept} turn(s), ~${r.context.approx_tokens} tokens`;
    } catch (e) { wait.textContent = e.message; wait.classList.add("flag"); }
  }
  input.addEventListener("keydown", e => e.key === "Enter" && ask());
})();
