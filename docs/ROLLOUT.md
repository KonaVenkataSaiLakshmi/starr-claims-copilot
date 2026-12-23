# Discovery, rollout and risks (M1)

## Discovery questions (week 0)
1. Real SOAP contract, session lifetime, rate limits, whether `GetPolicy` returns first policy start date and sum insured.
2. Document mix beyond the sample: handwriting share, languages, photo vs scan quality.
3. Who may override, and what reasons the regulator needs recorded.
4. Hosting: which in-India environment, whether any LLM endpoint is permitted there.

## Pilot (4 weeks, 5 officers)
| Week | Mode | Exit criterion |
|---|---|---|
| 1 | **Shadow**: system runs on live claims, officers work as usual and compare | field F1 ≥ 0.98; zero crashes on real scans |
| 2 | **Assist**: officers start from the system's recommendation, all decisions human | override rate < 20%; median officer time per claim down ≥ 50% |
| 3 | **Fast-track lane**: `fast_track` claims need a one-click confirmation (`auto_decide: []` during the pilot; automatic decisions only after the claims head and compliance agree) | payable error vs officer final = 0 on ≥ 95% |
| 4 | Review with compliance; go/no-go | no unexplained money difference; audit chain verified |

## Success metrics
Machine turnaround (p50/p95), officer time to decision, end-to-end turnaround vs 4-day baseline, override rate and reasons, payable error vs final, fraud flags precision (officer-confirmed), cost per claim. All except the last two are in `/api/metrics`.

## Risks and mitigations
| Risk | Mitigation |
|---|---|
| OCR misreads an amount | Printed total as checksum; re-read verification; genuine mismatch goes to an officer |
| SOAP contract differs from assumptions | Contract isolated in one dataclass; probe script; mock core for tests |
| Core down or slow | Outbox + retries + reconcile; decisions are never lost |
| Mid-week scope change | Rules are data files; change = new file + changelog + re-run evals |
| LLM hallucination | LLM never computes; quotes verified verbatim; works without LLM |
| Automation bias | `query` cannot be confirmed without a written note, or changed without a reason; every number links to its source |
| Data residency | Local OCR, on-prem compose, in-region LLM endpoint only |
| Fraud false positives annoy officers | Each disagreement is re-read before flagging; flags show evidence |

## Residency approach
Process and store in the India deployment only; no third-party OCR; LLM clause review through an in-region base URL; no claim data in logs beyond IDs.
