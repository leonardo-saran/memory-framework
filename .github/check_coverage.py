"""Fail closed on incomplete measurements, missing modules or low coverage."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CRITICAL = {"attachments", "blocks", "hooks", "outbox", "review", "security", "session", "transcript"}
LINE_MIN = {"git_sync": 95, "rag": 95, "installers": 90}


def check(report):
    problems = []
    if not report["meta"]["branch_coverage"]:
        return ["Branch data missing"]
    files = report["files"]
    for path in sorted((ROOT / "src" / "vestigia").rglob("*.py")):
        name = path.relative_to(ROOT).as_posix()
        if name not in files:
            problems.append(f"Missing module {name}")
            continue
        summary = files[name]["summary"]
        minimum = 100 if path.stem in CRITICAL else LINE_MIN.get(path.stem, 90)
        if 100 * summary["covered_lines"] < minimum * summary["num_statements"]:
            problems.append(f"{name} requires {minimum}% line coverage")
        if path.stem in CRITICAL and summary["missing_branches"]:
            problems.append(f"{name} has uncovered branches {files[name]['missing_branches']}")
    totals = report["totals"]
    lines, branches = totals["num_statements"], totals["num_branches"]
    for label, count, total, minimum in [
        ("lines", totals["covered_lines"], lines, 99.5),
        ("branches", totals["covered_branches"], branches, 98),
        ("combined", totals["covered_lines"] + totals["covered_branches"], lines + branches, 99),
    ]:
        if not total or 100 * count < minimum * total:
            problems.append(f"Requires {minimum}% {label} coverage")
        if total:
            print(f"{label} {count}/{total} ({100 * count / total:.2f}%)")
    return problems


if __name__ == "__main__":
    errors = check(json.loads(Path(sys.argv[1]).read_bytes()))
    for error in errors:
        print(f"::error::{error}")
    raise SystemExit(bool(errors))
