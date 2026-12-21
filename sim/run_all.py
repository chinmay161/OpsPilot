"""One-command runner for the OpsPilot workflow-gap simulation suite."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SIM_DIR = Path(__file__).resolve().parent


def main() -> None:
    for script in ("run_matrix.py", "run_scenarios.py", "run_ui_audit.py"):
        print(f"=== Running {script} ===")
        res = subprocess.run([sys.executable, str(SIM_DIR / script)], check=False)
        if res.returncode != 0:
            raise SystemExit(res.returncode)
    print("All simulation suites completed.")


if __name__ == "__main__":
    main()
