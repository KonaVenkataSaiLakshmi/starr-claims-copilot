# Sample claims for the automated tests

Six fictional claims from the competition's claims pack, in the same layout as the full pack. The patients, hospitals and policies are made up.

| Claim | Why it is here |
|---|---|
| CLM004 | a clean claim; expected `approve`, 35,700 |
| CLM008 | the bill total does not match its lines; expected `query` |
| CLM032 | a second submission of CLM004's bill |
| CLM036 | the same bill page twice |
| CLM031, CLM035 | phone photos that must not be mistaken for Hindi |

`gold_set_20.json` keeps the full pack's file name but lists only the two claims here that have a published answer.

Run the tests that use them: `CLAIMS_PACK=$PWD/samples python -m pytest -q`. This rewrites `evals/reports/latest.json` with a two-claim
report; use the full pack for real accuracy numbers.
