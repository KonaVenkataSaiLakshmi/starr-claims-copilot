// The rollout plan (docs/ROLLOUT.md in full), with the gates measured live from /api/live.
const PILOT = [
  ["Week 0", "Baseline", "Time 100 claims decided by hand. Confirm hosting regions, the core contract and who may override. Replay the gold set.", "Baseline signed off by the claims head", "nothing reaches officers"],
  ["Week 1", "Shadow", "Five officers decide as usual and do not see the copilot. It runs on the same claims and the results are compared daily.", "Fields right ≥ 98% · payable exact ≥ 95% · no crash on a real scan", "no core writes"],
  ["Week 2", "Assisted", "Officers start from the recommendation and confirm or override every claim, with a reason.", "≥ 90% kept · officer time per claim down by half", "officers enter decisions in the core by hand"],
  ["Week 3", "Supervised writes", "Confirmed decisions go to the core and each is read back. Rehearse a core outage, a rollback and a rules change.", "Every write reconciled · no payment sent twice", "core writes on, automatic decisions off"],
  ["Week 4", "Limited autonomy", "The officer agent decides clean approvals and rejections under an amount cap. A person re-checks 1 in 5 approvals and every rejection.", "No wrong payment or rejection in the re-check", "automatic decisions on, with a cap"],
  ["Go / no-go", "Decision", "Claims head, compliance and IT review the evidence. Then 5 → 25 → all officers, two weeks at each step, same gates.", "All gates met, or the stage is repeated", "back one stage at any time"]];
const PILOT_RISKS = [
  ["An amount is misread", "Lines must add up to the printed total; a mismatch is read again, then goes to an officer", "Claims operations"],
  ["Officers click through (automation bias)", "Seeded wrong recommendations each week in assisted mode; a query needs a written note", "Claims head"],
  ["A fair claim is rejected automatically", "The clause review must confirm the clause; every automatic rejection is re-checked in the pilot; claimants can ask for a person", "Compliance"],
  ["The core is down or answers late", "Decisions wait in an outbox, are retried with the same request number and read back", "IT"],
  ["The language model is down or limited", "It never sets an amount. Without it the claim goes to a person", "IT"],
  ["Rules change mid-week", "A new rules file, gold set replayed, changelog entry; claims keep the version they were decided under", "Product"],
  ["Claim data leaves India", "See the data boundary: a hard gate before any real claim", "Compliance"]];
async function rolloutView(v) {
  const L = await load(v, "/api/live"), S = L.system;
  const list = items => h("ul", { class: "plan" }, items.map(([b, t]) => h("li", {}, h("b", {}, b + " "), t)));
  v.replaceChildren(
    h("div", { class: "card" }, h("h2", { style: "margin:0 0 4px" }, "Rollout: five officers, four weeks, one step of trust at a time"),
      h("p", { class: "hint" }, "The copilot starts by watching. Each stage opens only when the one before it meets its gate, and any stage can be undone the same day.")),
    h("div", { class: "stages" }, PILOT.map(([when, name, what, gateText, limit]) => h("div", { class: "card" }, h("div", { class: "hint" }, when), h("b", {}, name), h("p", {}, what), h("p", { class: "gatetext" }, "Gate: " + gateText), h("p", { class: "hint" }, "Control: " + limit)))),
    h("div", { class: "tgrid2" },
      h("div", { class: "card" }, h("h3", {}, "Gates, measured now on this site"), scorecard(L), h("p", { class: "hint" }, "This site holds sample claims, so these show that the measuring works. They are not pilot results.")),
      h("div", { class: "card" }, h("h3", {}, "Stop and go back a stage when"), list([["Money:", "one wrong payment reaches the core."], ["Trust:", "overrides pass 20% in a day, or an officer reports a wrong rejection."], ["Fraud:", "a planted case is missed."], ["Records:", "the audit chain does not verify."], ["Service:", "the oldest waiting claim passes 4 hours."]]),
        h("p", { class: "hint" }, "How: auto_decide: [] stops automatic decisions, SOAP_PUSH_DECISIONS=false stops core writes, and the previous release can be restored. Claims and audit records stay.")),
      h("div", { class: "card" }, h("h3", {}, "Data boundary"), list([["Required before a real claim:", "app, database, document reading, language model, backups and logs all in India, or on the insurer's own servers with Docker Compose."], ["This demo is not there yet:", "it stores and runs in Singapore, and its language model is hosted in the US. Sample claims only."], ["Always:", "secrets stay on the server; names and policy numbers are not sent to the clause review; every view and download of a document is recorded."]]))),
    h("div", { class: "card" }, h("h3", {}, "Who decides what"), list([["Rules engine:", "every rupee, waiting periods, limits, co-pay, fraud checks and the recommendation."], ["Language model:", "explains clauses with quotes that are checked word for word. It cannot change an amount or a decision."], ["Officer agent:", "confirms a clean approval or rejection when rules, clause review and core all agree. Off until week 4 of a pilot."], ["Officer:", "every partial and query, and may override any decision with a reason."], ["Claims head and compliance:", "each stage gate, the automatic amount cap and every rules version."]])),
    h("div", { class: "card" }, h("h3", {}, "Risks"), h("table", {}, h("thead", {}, h("tr", {}, ["Risk", "Control", "Owner"].map(x => h("th", {}, x)))), h("tbody", {}, PILOT_RISKS.map(r => h("tr", {}, r.map(x => h("td", {}, x))))))),
    h("div", { class: "card" }, h("h3", {}, "Changing the rules during the week"), h("p", {}, `Now in force: ${S.rules_version}. A change is a new dated rules file with its own test claims. The gold set is replayed, the differences go in the changelog, compliance approves, then it is released.`)));
}
