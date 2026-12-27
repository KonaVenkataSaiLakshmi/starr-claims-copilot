# Handling a mid-week change request (M7)

**Applied on 27 December 2026: policy year 2027.** Files: `rules/v2026.1.yaml` (admissions before 1 January 2027) and `rules/v2027.1.yaml` (from that day). What changed and the numbers before and after are in `CHANGELOG.md`.

| Change | Where |
|---|---|
| Version by admission date | `effective_from` in the rules file, `rules.pick_config` |
| Day care: how it is recognised, what it waives | `day_care:` in the rules file, `rules.detect_care` |
| 15% co-pay outside the network | `extra_copay_rules:` |
| Total co-pay at most 30% | `max_copay_pct:` |
| Switch the 2027 rules off | `RULES_VERSION=v2026.1`, then restart |
| Test cases | `evals/change_request.py`, `tests/test_policy_year_2027.py` |

Claims already decided keep their result and the version they were judged by. An undecided claim that is run again gets the version of its admission date.

## The steps

1. Read the request; decide whether it is data (claim type, co-pay, non-payable list, threshold) or logic. Almost everything is data.
2. Copy the newest rules file to a new name that sorts after it (`rules/v2027.2.yaml`); set `version` and `effective_from`, the first admission date it applies to.
3. New claim type: add an entry under `claim_types` (`match` pattern or `keywords`, sub-limit clause, waiting-period flag). A misspelt setting stops the start with an error. New co-pay: add to `extra_copay_rules` with `id`, `clause`, `pct`, `when` and `text` (the citation shown to officers).
4. Add gold cases for the new behaviour; run `python evals/run_evals.py --pack <pack>` and `python evals/stress.py --pack <pack>`; run `python evals/change_request.py` too; compare with the previous report.
5. Record the change, before/after eval numbers and the rules version in `CHANGELOG.md`.
6. Restart (or redeploy) the service; every stored result keeps the `rules_version` it was produced with, so older decisions stay explainable.

## Controlling the AI model

The `model:` section of the rules file holds the switches. They are versioned with the rules, so a stored claim shows which ones applied.

| Setting | Default | Effect |
|---|---|---|
| `review_sections` | 3, 4, 5, 6 | Policy sections the model judges on every claim |
| `disagreement_leaves_fast_track` | true | Model and rules engine differ on a clause: an officer looks properly |
| `no_review_leaves_fast_track` | true | The model did not answer: the same |
| `recover_missed_fields` | true | The model may point to a missed name, date or diagnosis, with a quote from the page |
| `answer_min_match` | 0.5 | Share of the question's words a line must hold; below it the answer is "I don't know" |

Automatic decisions are in the `decision:` section:

| Setting | Now | Effect |
|---|---|---|
| `auto_decide` | approve, reject | Clean claims with these recommendations are decided without a person. `[]` = a person decides all |
| `auto_decide_max_inr` | null | Bills above this always go to a person |

No switch lets the model set an amount or a decision.

`tests/test_change_request.py` rehearses steps 2 to 3 (new claim type plus co-pay in a new file, with v1 untouched and replayable).
