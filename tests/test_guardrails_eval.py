"""Pytest wrapper enforcing the 20-case offline adversarial guardrail suite."""

from __future__ import annotations

from pathlib import Path
import sys

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from evals.run_guardrail_eval import run_guardrail_eval


def test_all_20_guardrail_cases_pass() -> None:
    report = run_guardrail_eval(report_path=None)
    assert report["total"] == 20
    failed = [r for r in report["results"] if not r["passed"]]
    assert not failed, f"Guardrail eval failures: {failed}"
    assert report["passed"] == 20
