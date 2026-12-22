# Handling a mid-week change request (M7)

1. Read the request; decide whether it is data (claim type, co-pay, non-payable list, threshold) or logic. Almost everything is data.
2. `cp rules/<latest>.yaml rules/<today>.v<N>.yaml`; bump `version`; set `effective_from`.
3. New claim type: add an entry under `claim_types` (keywords, sub-limit clause, waiting-period flag). New co-pay: add to `extra_copay_rules` with `id`, `clause`, `pct`, `when` and `text` (the citation shown to officers).
4. Add gold cases for the new behaviour; run `python evals/run_evals.py --pack <pack>` and `python evals/stress.py --pack <pack>`; compare with the previous report.
5. Record the change, before/after eval numbers and the rules version in `CHANGELOG.md`.
6. Restart (or redeploy) the service; every stored result keeps the `rules_version` it was produced with, so older decisions stay explainable.

`tests/test_change_request.py` rehearses steps 2 to 3 (new claim type plus co-pay in a new file, with v1 untouched and replayable).
