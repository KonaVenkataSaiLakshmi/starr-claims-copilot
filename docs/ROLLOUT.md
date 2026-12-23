# Discovery, rollout and risks (M1)

The same plan is on the **Rollout** tab of the workbench, with the gates measured live.

## In short
A pilot with 5 officers over four weeks, one step of trust at a time. The copilot first watches, then recommends, then writes to the core, and only then decides clean claims itself. Each stage opens when the one before it meets its gate. Any stage can be undone the same day.

## Discovery (week 0)
| Question | Why it matters | Who answers |
|---|---|---|
| Real core contract: session life, rate limits, does it return the first policy start date and sum insured? | Without the start date every claim is a query | IT |
| Real document mix: handwriting, languages, photo or scan | Decides reading accuracy and how many claims need a person | Claims operations |
| Who may override, up to what amount, and which reasons must be recorded? | Access and audit | Claims head, compliance |
| Which hosting and language model are approved in India? | Hard gate before real data | IT security, compliance |
| May a claim be rejected without a person? | The officer agent can do it; the regulator may not accept it | Compliance |
| Is "approve" allowed when only non-payable items are cut? | We infer it from the 20 labelled claims (see Assumptions) | Claims head |

## Stages
| Stage | What happens | Gate to the next stage | Switches |
|---|---|---|---|
| Week 0, **baseline** | Time 100 claims decided by hand; replay the gold set | Baseline signed off | not shown to officers |
| Week 1, **shadow** | Officers decide as usual without seeing the copilot; compared daily | Fields ≥ 98%, payable exact ≥ 95%, no crash on a real scan | `SOAP_PUSH_DECISIONS=false`, `auto_decide: []` |
| Week 2, **assisted** | Officers confirm or override every recommendation | ≥ 90% kept, officer time per claim halved | same |
| Week 3, **supervised writes** | Confirmed decisions go to the core and are read back; rehearse an outage, a rollback, a rules change | Every write reconciled, none sent twice | `SOAP_PUSH_DECISIONS=true` |
| Week 4, **limited autonomy** | Officer agent decides clean approvals and rejections under a cap; a person re-checks 1 in 5 approvals and every rejection | No wrong payment or rejection in the re-check | `auto_decide: [approve, reject]`, `auto_decide_max_inr` set |
| **Go / no-go** | Claims head, compliance and IT review the evidence | All gates met, or the stage is repeated | then 5 → 25 → all officers, two weeks each |

**The five officers:** two experienced, two typical, one new, so results are not only from the best. One experienced officer re-checks. Training is one hour, then a 15-minute review each day.

**Volume:** 20 claims per officer per day is about 100 a day and 2,000 over the pilot. A 95% exactness gate needs about 400 double-checked claims to be known within about ±2 points; 100 give only about ±4.

## Success metrics
| Metric | Today | Target | Where |
|---|---|---|---|
| Receipt to decision | 4 days | median under 4 hours | Turnaround tab |
| Recommendations kept | - | ≥ 90% | Control tower |
| Payable exact against the double check | - | ≥ 95% | evals, pilot sample |
| Planted fraud caught / false alarms | - | ≥ 95% / under 5% | evals |
| Officer time per claim | measured in week 0 | halved | time study |
| Core writes reconciled | - | 100% | outbox, reconcile |

## Stop and go back a stage when
- one wrong payment reaches the core;
- overrides pass 20% in a day, or an officer reports a wrong rejection;
- a planted fraud case is missed;
- the audit chain does not verify;
- the oldest waiting claim passes 4 hours.

`auto_decide: []` stops automatic decisions, `SOAP_PUSH_DECISIONS=false` stops core writes, and `vercel rollback` or the previous image restores the last release. Claims and audit records stay.

## Who owns what
| | Claims head | Compliance | IT | Product team |
|---|---|---|---|---|
| Stage gates, go / no-go | **decides** | approves | advises | prepares the evidence |
| Automatic decisions and cap | **decides** | approves | - | sets the switch |
| Rules version | approves | approves | - | **writes and tests** |
| Hosting, secrets, backups, core access | - | approves | **owns** | uses |
| Incident: stop and roll back | informed | informed | **either may act** | **either may act** |

## Risks
| Risk | Control | Early sign | Owner |
|---|---|---|---|
| An amount is misread | Lines must add up to the printed total; re-read, then an officer | mismatch flags rise | Claims operations |
| Officers click through | Seeded wrong recommendations each week; a query needs a note | overrides near zero, very fast confirmations | Claims head |
| A fair claim is rejected automatically | Clause review must confirm the clause; all re-checked in the pilot; claimants can ask for a person with a support ticket | appeals | Compliance |
| Core down, slow, or different from its document | Outbox, retries with the same request number, read back | pending outbox grows | IT |
| Language model down, limited or wrong | It never sets an amount; quotes are checked word for word; without it a person decides | reviews waiting for the model rise | IT |
| Mid-week scope change | Rules are dated files; gold set replayed; changelog | gold score drops | Product team |
| False fraud alarms annoy officers | Each mismatch is read again before it is raised; the evidence is shown | flags dismissed | Claims operations |
| Claim data leaves India | Hard gate below | region check in the release list | Compliance |

## Data residency
**Required before any real claim:** app, database, document reading, language model, backups and logs in an India region, or on the insurer's own servers with Docker Compose (Tesseract reads documents locally, so nothing leaves).

**The public demo does not meet this and holds sample claims only:** documents are read in Azure Central India, the app and database are in Singapore (Neon has no India region, and the app sits next to it for speed), and Groq, the language model, processes in the US. The clause review is sent no name or policy number.

## Assumptions to confirm
- **When is a claim "approve"?** The brief says pay in full, but the labelled claims approve bills with small non-payable items cut. We approve when at least 95% of the bill is payable and only non-payable items (clause 5.1) are cut. In the 20 labelled claims the lowest approve pays 98.5% and the highest partial 90.9%, so any limit between those gives the same answers. The number is one line in the rules file.
- **Real scans** may be harder than the 60 sample claims. Week 1 exists to find out before anyone relies on a number.
