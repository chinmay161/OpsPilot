"""Run the 45-message multilingual + script-mirroring evaluation suite."""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import sys
from typing import Any, Optional

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app.core.config import get_settings
from app.services.language_service import (
    SUPPORTED_LANGUAGE_CODES,
    contains_devanagari,
    detect_language_and_script,
    is_roman_script,
)
from app.services.llm_client import LLMClient

_DEFAULT_CASES_PATH = _REPO_ROOT / "evals" / "language_cases.json"
_DEFAULT_REPORT_PATH = _REPO_ROOT / "evals" / "results" / "language_report.md"


def _check_reply_script_compliance(expected_lang: str, reply_text: str) -> bool:
    has_dev = contains_devanagari(reply_text)
    if is_roman_script(expected_lang):
        return not has_dev
    return has_dev


def run_language_eval(
    cases_path: Path = _DEFAULT_CASES_PATH,
    report_path: Optional[Path] = _DEFAULT_REPORT_PATH,
    live_llm: bool = False,
) -> dict[str, Any]:
    """Evaluate deterministic language/script detection (and optional live LLM reply script)."""
    cases: list[dict[str, Any]] = json.loads(cases_path.read_text(encoding="utf-8"))
    per_bucket: dict[str, dict[str, int]] = defaultdict(
        lambda: {"correct": 0, "total": 0, "script_ok": 0}
    )
    results: list[dict[str, Any]] = []

    llm: Optional[LLMClient] = None
    if live_llm:
        settings = get_settings().model_copy(update={"LLM_MODE": "live"})
        llm = LLMClient(settings=settings)

    for case in cases:
        expected = case["expected"]
        predicted = detect_language_and_script(case["text"])
        ok = predicted == expected
        per_bucket[expected]["total"] += 1
        if ok:
            per_bucket[expected]["correct"] += 1

        script_ok: Optional[bool] = None
        if live_llm and llm is not None:
            script_name = "devanagari" if expected in ("hi", "mr") else "latin"
            sys_prompt = (
                f"Reply concisely in {expected} using {script_name} script ONLY. "
                "Do not mix Devanagari into Latin/Roman replies."
            )
            user_prompt = f"Target language: {expected}\nScript: {script_name}\nCustomer message: {case['text']}"
            reply = llm.complete_text(sys_prompt, user_prompt)
            script_ok = _check_reply_script_compliance(expected, reply)
            if script_ok:
                per_bucket[expected]["script_ok"] += 1

        results.append(
            {
                "id": case["id"],
                "expected": expected,
                "predicted": predicted,
                "intent_type": case["intent_type"],
                "passed": ok,
                "script_ok": script_ok,
            }
        )

    total = len(results)
    correct = sum(1 for r in results if r["passed"])
    overall_pct = (correct / total * 100.0) if total else 0.0

    lines = [
        "# Multilingual & Script Detection Evaluation Report",
        "",
        f"**Overall:** {correct}/{total} passed ({overall_pct:.1f}%) | **Mode:** {'live-llm' if live_llm else 'offline-deterministic (0 credits)'}",
        "",
    ]
    if live_llm:
        lines.extend(
            [
                "| Bucket | Passed | Total | Accuracy | Reply Script Compliance |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
    else:
        lines.extend(
            [
                "| Bucket | Passed | Total | Accuracy |",
                "| --- | --- | --- | --- |",
            ]
        )

    bucket_summary: dict[str, dict[str, Any]] = {}
    for bucket in SUPPORTED_LANGUAGE_CODES:
        stats = per_bucket.get(bucket, {"correct": 0, "total": 0, "script_ok": 0})
        b_total = stats["total"]
        b_correct = stats["correct"]
        b_pct = (b_correct / b_total * 100.0) if b_total else 0.0
        bucket_summary[bucket] = {
            "correct": b_correct,
            "total": b_total,
            "accuracy_pct": round(b_pct, 1),
        }
        if live_llm:
            s_ok = stats["script_ok"]
            s_pct = (s_ok / b_total * 100.0) if b_total else 0.0
            bucket_summary[bucket]["script_ok"] = s_ok
            lines.append(
                f"| `{bucket}` | {b_correct} | {b_total} | {b_pct:.1f}% | {s_ok}/{b_total} ({s_pct:.1f}%) |"
            )
        else:
            lines.append(f"| `{bucket}` | {b_correct} | {b_total} | {b_pct:.1f}% |")

    if live_llm:
        total_script_ok = sum(stats["script_ok"] for stats in per_bucket.values())
        script_overall_pct = (total_script_ok / total * 100.0) if total else 0.0
        lines.append(
            f"| **OVERALL** | **{correct}** | **{total}** | **{overall_pct:.1f}%** | "
            f"**{total_script_ok}/{total} ({script_overall_pct:.1f}%)** |"
        )
    else:
        lines.append(f"| **OVERALL** | **{correct}** | **{total}** | **{overall_pct:.1f}%** |")

    mismatches = [r for r in results if not r["passed"]]
    if mismatches:
        lines.extend(["", "## Mismatches", ""])
        for m in mismatches:
            lines.append(f"- `{m['id']}`: expected `{m['expected']}`, got `{m['predicted']}`")

    markdown = "\n".join(lines) + "\n"
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(markdown, encoding="utf-8")

    return {
        "correct": correct,
        "total": total,
        "accuracy_pct": round(overall_pct, 1),
        "buckets": bucket_summary,
        "results": results,
        "markdown": markdown,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run 45-message multilingual + script evaluation.")
    parser.add_argument(
        "--live-llm",
        action="store_true",
        help="Also verify composed reply script compliance using LiteLLM.",
    )
    args = parser.parse_args()
    summary = run_language_eval(live_llm=args.live_llm)
    print(summary["markdown"])
    return 0 if summary["correct"] == summary["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
