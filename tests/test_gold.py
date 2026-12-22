"""Regression guard: the real pipeline must stay perfect on the 20 labelled claims."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

PACK = Path(os.getenv("CLAIMS_PACK", "/home/claude/work/pack"))
ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(not (PACK / "gold_set_20.json").exists(), reason="claims pack not available")
def test_gold_set_fully_correct():
    subprocess.run([sys.executable, "evals/run_evals.py", "--pack", str(PACK)], cwd=ROOT, check=True, capture_output=True, timeout=900)
    rep = json.loads((ROOT / "evals/reports/latest.json").read_text())
    assert rep["summary"]["decision_accuracy"] == 1.0
    assert rep["summary"]["field_f1_micro"] >= 0.99
    assert rep["summary"]["payable_abs_error_inr"]["within_1_rate"] == 1.0
