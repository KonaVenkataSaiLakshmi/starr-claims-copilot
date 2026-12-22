"use strict";
// Extra claim-view panels: Confidence, Receipts, Report. All three read the same evidence pack the assistant uses (/api/claims/{id}/report).
async function openWithAuth(path) {                                   // downloads need the officer header, so fetch then open as a blob
  const r = await fetch(path, { headers: { "X-Officer": officer() } });
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
  const url = URL.createObjectURL(await r.blob()); window.open(url, "_blank", "noopener"); setTimeout(() => URL.revokeObjectURL(url), 60000);
}
const meter = (v, level) => h("span", { class: "meter" }, h("i", { class: "m-" + level, style: `width:${Math.round((v || 0) * 100)}%` }));
function lazy(load) { const box = h("div", { class: "card" }, h("p", { class: "muted" }, "Loading…")); load(box).catch(e => box.replaceChildren(h("p", { class: "flag" }, e.message))); return box; }
// ---- expandable JSON/metadata viewer: typed, collapsible, searchable, copyable (replaces dumping JSON as text)
function jsonTree(value, opts = {}) {
  const root = h("div", { class: "jt" }), bar = h("div", { class: "jt-bar" });
  const filter = h("input", { class: "jt-filter", placeholder: "Filter keys and values…", type: "search" });
  let openAll = null;
  const hit = (k, v, needle) => (String(k).toLowerCase().includes(needle)) || (v !== null && typeof v !== "object" && String(v).toLowerCase().includes(needle));
  const matches = (k, v, needle) => !needle || hit(k, v, needle) || (v && typeof v === "object" && Object.entries(v).some(([kk, vv]) => matches(kk, vv, needle)));
  const prim = v => v === null ? h("span", { class: "jt-null" }, "null") : typeof v === "string" ? h("span", { class: "jt-s" }, '"' + (v.length > 300 ? v.slice(0, 300) + "…" : v) + '"')
    : typeof v === "number" ? h("span", { class: "jt-n" }, String(v)) : h("span", { class: "jt-b" }, String(v));
  function node(k, v, depth, needle) {
    if (!matches(k, v, needle)) return null;
    const key = k === "" ? null : h("span", { class: "jt-k" }, k, h("span", { class: "jt-c" }, ": "));
    if (v === null || typeof v !== "object") return h("div", { class: "jt-row" }, key, prim(v));
    const entries = Array.isArray(v) ? v.map((x, i) => [String(i), x]) : Object.entries(v);
    const meta = Array.isArray(v) ? `[${entries.length}]` : `{${entries.length}}`;
    const d = h("details", { class: "jt-node" }), sum = h("summary", {}, key, h("span", { class: "jt-meta" }, meta));
    if (openAll === true || (openAll === null && (depth < (opts.open ?? 1) || needle))) d.open = true;
    let built = false;
    const build = () => { if (built) return; built = true; entries.forEach(([kk, vv]) => { const n = node(kk, vv, depth + 1, needle); if (n) d.append(n); }); };
    d.append(sum); if (d.open) build(); d.addEventListener("toggle", () => d.open && build());
    return d;
  }
  const paint = () => { const needle = filter.value.trim().toLowerCase(); root.replaceChildren(); const n = node("", value, 0, needle); root.append(n || h("div", { class: "muted" }, "No match.")); };
  filter.addEventListener("input", () => { openAll = null; paint(); });
  bar.append(filter, h("button", { onclick: () => { openAll = true; paint(); } }, "Expand all"), h("button", { onclick: () => { openAll = false; paint(); } }, "Collapse all"),
    h("button", { onclick: e => { navigator.clipboard.writeText(JSON.stringify(value, null, 2)); e.target.textContent = "Copied"; setTimeout(() => e.target.textContent = "Copy JSON", 1200); } }, "Copy JSON"));
  paint();
  return h("div", { class: "jt-wrap" }, bar, root);
}
const outcomeBadge = o => o ? h("span", { class: "badge b-" + (o === "full" ? "approve" : o) }, o.toUpperCase()) : h("span", { class: "muted" }, "-");

function extraPanels(id, show) {
  const rep = () => api(`/api/claims/${encodeURIComponent(id)}/report`);
  return {
    Confidence: lazy(async box => {
      const r = await rep(), cf = r.confidence;
      box.replaceChildren(h("h3", {}, "Reading confidence"), h("p", {}, "Overall ", h("b", {}, cf.level), cf.overall != null ? ` (lowest key field ${(cf.overall * 100).toFixed(0)}%)` : "", h("span", { class: "hint" }, "  · how clearly the documents were read, not the chance the claim is right")),
        cf.reasons.length ? h("div", {}, cf.reasons.map(x => h("div", { class: "flag" }, x))) : h("p", { class: "muted" }, "Nothing was read unclearly."),
        h("div", { class: "kv" }, r.fields.map(f => [h("div", { class: "k" }, f.label), h("div", {}, f.value == null ? h("span", { class: "muted" }, "not found") : String(f.value), " ", meter(f.confidence, f.level), h("span", { class: "hint" }, f.confidence != null ? " " + (f.confidence * 100).toFixed(0) + "%" : "")),
          f.page != null ? h("a", { onclick: () => show(f.page) }, `p.${f.page + 1} ↗`) : h("span")]).flat()),
        h("h3", { style: "margin-top:12px" }, "Pages"), h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Page"), h("th", {}, "Type"), h("th", { class: "num" }, "Type match"), h("th", { class: "num" }, "OCR"), h("th", {}, "Script"))),
          h("tbody", {}, r.pages.map(p => h("tr", { class: "click", onclick: () => show(p.idx) }, h("td", {}, p.idx + 1), h("td", {}, p.doc_type), h("td", { class: "num" }, p.type_score != null ? Math.round(p.type_score) + "%" : "-"), h("td", { class: "num" }, p.ocr_conf != null ? p.ocr_conf + "%" : "-"), h("td", {}, p.script === "latin" ? "English" : "Hindi (review)"))))));
    }),
    Receipts: lazy(async box => {
      const [docs, r] = await Promise.all([api(`/api/claims/${encodeURIComponent(id)}/documents`), rep()]);
      box.replaceChildren(h("h3", {}, "Receipts and documents as received"), h("p", { class: "hint" }, "Originals are immutable and content-addressed; every download is written to the audit log."),
        h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "#"), h("th", {}, "File"), h("th", {}, ""))), h("tbody", {}, docs.map(d => h("tr", {}, h("td", {}, d.index + 1), h("td", {}, d.name), h("td", {}, d.available ? h("button", { onclick: () => openWithAuth(d.url).catch(e => alert(e.message)) }, "Open original") : h("span", { class: "muted" }, "purged (retention)")))))),
        r.declared ? h("div", { style: "margin-top:10px" }, h("h3", {}, "Typed by the claimant in chat (self-reported)"), h("div", { class: "kv" }, Object.entries(r.declared).filter(([k, v]) => v && !["notes", "items"].includes(k)).map(([k, v]) => [h("div", { class: "k" }, k.replace(/_/g, " ")), h("div", {}, String(v)), h("span")]).flat())) : "");
    }),
    Metadata: lazy(async box => {
      const [r, c] = await Promise.all([rep(), api("/api/claims/" + encodeURIComponent(id))]);
      const sections = [["Result (what the hook returns)", c.result], ["Outcome and hold reasons", c.result && c.result.outcome], ["Fields with evidence", c.analysis && c.analysis.fields],
        ["Calculation ledger", c.result && c.result.ledger], ["Calculation trace", c.result && c.result.trace], ["Clauses cited", c.result && c.result.citations],
        ["Fraud and quality signals", c.result && c.result.flags], ["Member of record", c.member], ["Prescriptions (knowledge base)", c.prescriptions || []], ["Timings and cost", c.timings],
        ["Audit trail", c.audit], ["Core outbox", c.outbox], ["Declared by claimant", c.declared]].filter(([, v]) => v != null);
      box.replaceChildren(h("h3", {}, "Metadata"), h("p", { class: "hint" }, "Every stored record for this claim as an expandable tree. Click a node to open it; use the filter to find a key or value."),
        ...sections.map(([title, v], i) => h("details", { class: "jt-sec", open: i === 0 }, h("summary", {}, title), jsonTree(v, { open: i === 0 ? 1 : 0 }))));
    }),
    Report: lazy(async box => {
      const r = await rep(), c = r.calculation;
      box.replaceChildren(h("h3", {}, "Evidence report"), h("p", {}, "Fields, calculation with clause text, signals, confidence and the full audit trail in one printable page."),
        h("div", { class: "row" }, h("button", { class: "primary", onclick: () => openWithAuth(`/api/claims/${encodeURIComponent(id)}/report?format=html`).catch(e => alert(e.message)) }, "Open printable report"), h("button", { onclick: () => navigator.clipboard.writeText(JSON.stringify(r, null, 2)) }, "Copy JSON")),
        c ? h("p", { class: "hint" }, `Billed ${inr(c.billed)} → payable ${inr(c.payable)} · ${c.ledger.length} lines · ${c.citations.length} clause(s) cited · ${r.audit.length} audit entries`) : "");
    }),
  };
}
